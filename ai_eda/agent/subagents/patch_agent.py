"""Patch Agent: apply a minimal RTL edit from a structured repair brief."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from ai_eda.agent.projects import get_project
from ai_eda.rtl.runner import _cpu_feature_compile_flags

from .base import SubAgent
from .common import combine_files, extract_json_payload, safe_project_path, validate_patch_files
from .l1_memory import render_l1_memory
from .l1_preflight import _l1_icache_same_cycle_preflight, _same_cycle_refill_evidence, repair_l1_icache_geometry_from_preflight


PATCH_SYSTEM = """Before returning a complete-file patch, compare it with supplied current RTL and omit unchanged files.\nYou are the RTL Patch Agent. In one patch round, fix ALL independent root causes and directly failing checks listed in this run-local repair brief, not just the first item. Combine compatible fixes across implicated files into one coherent patch; do not defer an independently actionable issue to a later round.
Read only the brief, same-run failure packet, necessary Spec constraints, selected complete RTL files, and frozen interface contracts.
Do not redesign the project or change unrelated files, top-level ports, or the teacher testbench. Yosys preflight and the Icarus teacher simulation are independent: a Yosys parse/synthesis failure does not block or invalidate Icarus results. When the packet contains concrete Icarus assertion/trace failures, fix those in this same patch round along with the exact Yosys error; never defer them on the claim that preflight prevents simulation.
For the L1 RV32I I/D-cache task, repair all independently supported root causes in the current packet while deferring symptoms that are causally downstream; use the local ICache behavior gate to exclude already-fixed cache hypotheses. Always use the complete changed-file JSON schema {"files":[{"path":string,"content":string}],"notes":string}; do not use exact edits. For other tasks, prefer exact edits in this JSON schema: {"edits":[{"path":string,"search":string,"replace":string,"reason":string}],"notes":string}.
Each search string must be copied exactly from the supplied current RTL and must occur exactly once. Each replacement must differ and directly address a cited failure. For compile errors, fix the exact unresolved symbol or syntax error identified by compiler_errors/compiler_error_contexts; do not change code merely because of Icarus "sorry" informational messages or warnings. Do not invent dummy signals, alter interfaces, or speculate when a diagnostic context is provided. For an Icarus variable-index error on unpacked cache arrays, use explicit case branches with constant array indices and fixed word slices; do not replace the dynamic index with a procedural loop index. Verify every prior explicit compiler error is absent from the proposed patch before returning it. You may also modify a same-run Plan module omitted from related_files only when the local Icarus compile preflight gives an exact source context for that file; include any necessary instance/caller file from the same Plan and keep all changes tied to those diagnostics.
If exact edits cannot be made safely, you may return complete changed files as {"files":[{"path":string,"content":string}],"notes":string}. Never return unchanged RTL.
"""


def _apply_exact_edits(
    payload: dict[str, Any], current: dict[str, str], selected: list[str]
) -> tuple[dict[str, str], list[str]]:
    """Apply exact edits atomically per file; salvage other files if one search is stale."""
    edits = payload.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ValueError("Patch Agent returned neither changed files nor exact edits")
    allowed = set(selected)
    updated = dict(current)
    touched: set[str] = set()
    invalid_paths: set[str] = set()
    warnings: list[str] = []
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("Patch Agent edit entry is invalid")
        path = str(item.get("path") or "").replace("\\", "/")
        search = item.get("search")
        replacement = item.get("replace")
        if path not in allowed or path not in updated:
            raise ValueError(f"Patch Agent edit path is outside the selected files: {path}")
        if not isinstance(search, str) or not search.strip() or not isinstance(replacement, str):
            raise ValueError(f"Patch Agent edit for {path} needs non-empty search and string replace")
        if search == replacement:
            raise ValueError(f"Patch Agent edit is a no-op in {path}")
        count = updated[path].count(search)
        if count == 1:
            updated[path] = updated[path].replace(search, replacement, 1)
            touched.add(path)
            continue
        # Permit formatting-only drift when the same token sequence occurs exactly once.
        if count == 0:
            pattern = re.compile(r"\s+".join(re.escape(token) for token in search.split()))
            matches = list(pattern.finditer(updated[path]))
            if len(matches) == 1:
                match = matches[0]
                updated[path] = updated[path][:match.start()] + replacement + updated[path][match.end():]
                touched.add(path)
                continue
        invalid_paths.add(path)
        warnings.append(
            f"{path}: exact search matched {count} times; normalized-whitespace match "
            f"matched {len(matches) if count == 0 else 0} times. Edits for this file were skipped."
        )
    changed = {
        path: updated[path]
        for path in touched
        if path not in invalid_paths and updated[path] != current[path]
    }
    if not changed:
        detail = "; ".join(warnings) or "Patch Agent edits did not change any selected RTL"
        raise ValueError(detail)
    return changed, warnings


def _iverilog_compile_errors(files: dict[str, str], project: dict[str, Any]) -> list[str]:
    """Compile candidate RTL with the fixed teacher TB, without running simulation."""
    testbench = Path(str(project.get("testbench_path") or ""))
    top = str(project.get("testbench_top") or "")
    if not testbench.is_file() or not top:
        return ["compile preflight unavailable: teacher TB path/top missing"]
    with tempfile.TemporaryDirectory(prefix="agent_patch_compile_") as temp:
        temp_path = Path(temp)
        rtl_path = temp_path / "candidate.sv"
        exe_path = temp_path / "candidate.vvp"
        rtl_path.write_text(combine_files(files), encoding="utf-8")
        command = [
            "iverilog", "-g2012", *_cpu_feature_compile_flags(rtl_path),
            "-I", str(testbench.parent), "-s", top, "-o", str(exe_path),
            str(testbench), str(rtl_path),
        ]
        try:
            result = subprocess.run(command, text=True, capture_output=True, timeout=25, check=False)
        except FileNotFoundError:
            return ["compile preflight unavailable: iverilog executable not found"]
        except subprocess.TimeoutExpired:
            return ["Icarus compile preflight exceeded 25 seconds"]
    if result.returncode == 0:
        return []
    lines = (result.stderr or "").splitlines() + (result.stdout or "").splitlines()
    errors = [line.strip() for line in lines if re.search(r"\berror:|syntax error|Unable to bind|already bound|definition conflicts", line, re.I)]
    return errors[:24] or ["Icarus compile failed with a nonzero return code; inspect the supplied compiler output."]

def _files_for_compile_errors(errors: list[str], combined_source: str, allowed: set[str]) -> list[str]:
    lines = combined_source.splitlines()
    found: list[str] = []
    for error in errors:
        match = re.search(r"candidate\.sv:(\d+):", error)
        if not match:
            continue
        line_no = int(match.group(1))
        for index in range(min(line_no, len(lines)) - 1, -1, -1):
            marker = re.match(r"\s*//\s*file:\s*(.+?\.sv)\s*$", lines[index])
            if marker:
                path = marker.group(1).replace("\\", "/")
                if path in allowed and path not in found:
                    found.append(path)
                break
    return found




class PatchAgent(SubAgent):
    name = "patch_agent"
    title = "06 · Patch Agent"
    node_type = "patch_agent"
    MODEL_OPTIONS = {"thinking": False}

    def run(self, diagnosis_handoff: Path, attempt: int) -> Path:
        incoming = self.runtime.read_handoff(diagnosis_handoff)["payload"]
        artifacts = incoming.get("artifacts") or {}
        spec_ref, plan_ref, manifest_ref, brief_ref, packet_ref = (artifacts.get(k) for k in ("spec", "plan", "rtl_manifest", "repair_brief", "failure_packet"))
        if not all(isinstance(x, str) for x in (spec_ref, plan_ref, manifest_ref, brief_ref, packet_ref)):
            raise ValueError("Diagnoser → Patch Agent handoff 缺少 Spec 或必需 artifact")
        plan = self.runtime.read_json_artifact(plan_ref)
        manifest = self.runtime.read_json_artifact(manifest_ref)
        brief = self.runtime.read_json_artifact(brief_ref)
        packet = self.runtime.read_json_artifact(packet_ref)
        if not all(isinstance(x, dict) for x in (plan, manifest, brief, packet)):
            raise ValueError("Patch Agent 输入 artifact 格式无效")
        modules = {m.get("file"): m for m in plan.get("modules", []) if isinstance(m, dict) and isinstance(m.get("file"), str)}
        project = self.runtime.options.get("project") or get_project()
        is_l1_cache = str(project.get("id") or "") == "rv32i5_cache"
        hypotheses = brief.get("root_cause_hypotheses") or []
        same_cycle_trace = is_l1_cache and _same_cycle_refill_evidence(packet)
        integration_audit = packet.get("rtl_integration_audit") if isinstance(packet.get("rtl_integration_audit"), dict) else {}
        integration_findings = integration_audit.get("findings") if isinstance(integration_audit.get("findings"), list) else []
        icache_preflight_errors: list[str] = []
        if same_cycle_trace:
            current_icache_entry = next((entry for entry in (manifest.get("files") or []) if isinstance(entry, dict) and entry.get("path") == "rtl/icache.sv"), None)
            if current_icache_entry and isinstance(current_icache_entry.get("artifact"), str):
                current_icache = self.runtime.read_text_artifact(current_icache_entry["artifact"])
                icache_preflight_errors = _l1_icache_same_cycle_preflight(current_icache)
            else:
                icache_preflight_errors = ["current rtl/icache.sv artifact is missing"]
        same_cycle_refill = bool(same_cycle_trace and icache_preflight_errors)
        icache_gate_passed = bool(same_cycle_trace and not icache_preflight_errors)
        if is_l1_cache and integration_findings:
            static_hypotheses = [{
                "cause": f"Current-run static integration finding {item.get('rule')}: {item.get('evidence')}",
                "confidence": 0.98,
                "evidence": [str(item.get("evidence") or "")],
                "related_files": [path.strip() for path in str(item.get("files") or "").split(",") if path.strip() in modules],
                "symbols": [str(item.get("rule") or "")],
            } for item in integration_findings if isinstance(item, dict)]
            static_hypotheses = [item for item in static_hypotheses if item["related_files"]]
            selected = list(dict.fromkeys(path for item in static_hypotheses for path in item["related_files"]))[:6]
            brief_for_prompt = {**brief, "root_cause_hypotheses": static_hypotheses, "rtl_integration_audit": integration_audit}
        elif is_l1_cache and hypotheses:
            if same_cycle_refill:
                primary = next((h for h in hypotheses if isinstance(h, dict) and "rtl/icache.sv" in (h.get("related_files") or []) and any(word in str(h.get("cause") or "").lower() for word in ("refill", "handshake", "response"))), None)
                if primary is None:
                    primary = max((h for h in hypotheses if isinstance(h, dict) and "rtl/icache.sv" in (h.get("related_files") or [])), key=lambda h: float(h.get("confidence") or 0.0), default={})
                selected = ["rtl/icache.sv"] if "rtl/icache.sv" in modules else []
                brief_for_prompt = {**brief, "root_cause_hypotheses": [primary] if primary else [], "validation_goals": [
                    "Consume mem_resp_valid on the same edge as an accepted cache request; this interface has no response-ready signal and the response is a pulse.",
                    "A same-cycle response advances refill_word and must not leave refill_req_pending stuck high.",
                    "Complete four refill words at addresses base,+4,+8,+12; return the requested instruction, install the line, then serve a cache hit."]}
            elif icache_gate_passed:
                hypotheses_without_proven_cache_issue = []
                for hypothesis in hypotheses:
                    if not isinstance(hypothesis, dict):
                        continue
                    cause = str(hypothesis.get("cause") or "").lower()
                    if "address changes before mem_req_ready" in cause or "request changed before ready" in cause:
                        continue
                    paths = [str(path).replace("\\", "/") for path in (hypothesis.get("related_files") or []) if str(path).replace("\\", "/") != "rtl/icache.sv"]
                    if paths:
                        hypotheses_without_proven_cache_issue.append({**hypothesis, "related_files": paths})
                if hypotheses_without_proven_cache_issue:
                    primary = max(hypotheses_without_proven_cache_issue, key=lambda h: float(h.get("confidence") or 0.0))
                    selected = list(dict.fromkeys(primary.get("related_files") or []))[:4]
                    brief_for_prompt = {**brief, "root_cause_hypotheses": [primary], "icache_gate_passed": True}
                else:
                    primary = max((h for h in hypotheses if isinstance(h, dict)), key=lambda h: float(h.get("confidence") or 0.0), default={})
                    selected = [str(path).replace("\\", "/") for path in (primary.get("related_files") or []) if str(path).replace("\\", "/") != "rtl/icache.sv"][:4]
                    brief_for_prompt = {**brief, "root_cause_hypotheses": [{**primary, "related_files": selected}], "icache_gate_passed": True}
            else:
                primary = max((h for h in hypotheses if isinstance(h, dict)), key=lambda h: float(h.get("confidence") or 0.0), default={})
                selected = list(dict.fromkeys(str(path).replace("\\", "/") for path in (primary.get("related_files") or [])))[:3]
                brief_for_prompt = {**brief, "root_cause_hypotheses": [primary]}
        else:
            selected = list(dict.fromkeys(path for h in hypotheses if isinstance(h, dict) for path in (h.get("related_files") or [])))
            brief_for_prompt = brief
        if not selected or any(path not in modules for path in selected):
            raise ValueError("Repair brief 的修改范围为空或不在 Plan 中")
        selected = selected[:12]
        manifest_entries = manifest.get("files") or []
        current: dict[str, str] = {}
        entry_by_path = {}
        for entry in manifest_entries:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and isinstance(entry.get("artifact"), str):
                entry_by_path[entry["path"]] = entry
        for path in selected:
            entry = entry_by_path.get(path)
            if not entry:
                raise ValueError(f"当前 RTL manifest 缺少 {path}")
            current[path] = self.runtime.read_text_artifact(entry["artifact"])
        interfaces = {path: modules[path].get("interfaces", "") for path in selected}
        prompt_data = {
            "repair_brief": brief_for_prompt,
            "failure_evidence": {
                key: packet.get(key)
                for key in ("summary", "failure_stage", "timed_out", "first_mismatches", "failed_checks", "simulator_failures", "failure_test_summaries", "failure_groups", "critical_trace", "l1_fetch_trace", "rtl_integration_audit", "attempt_delta", "attempt_history", "last_progress", "prior_passed_tests", "preflight_audit", "compiler_errors", "compiler_error_contexts", "yosys_preflight", "compiler_log_excerpt", "simulator_log_excerpt")
            },
            "necessary_spec": packet.get("necessary_spec", ""),
            "interface_contracts": interfaces,
            "selected_current_rtl": current,
            "cross_run_failure_memory": render_l1_memory(json.dumps(packet, ensure_ascii=False)),
        }
        if is_l1_cache:
            prompt_data["failure_evidence"]["icache_behavioral_preflight"] = {
                "same_cycle_trace_observed": bool(same_cycle_trace),
                "current_rtl_passed": bool(same_cycle_trace and not icache_preflight_errors),
                "errors": icache_preflight_errors[:8],
                "scope": "same-cycle response, two-cycle backpressure stability, base/+4/+8/+12, all four word offsets in the filled line",
            }
            evidence = prompt_data["failure_evidence"]
            for key in ("preflight_audit", "compiler_log_excerpt", "simulator_log_excerpt", "compiler_error_contexts"):
                evidence.pop(key, None)
            evidence["critical_trace"] = (evidence.get("critical_trace") or [])[-12:]
            evidence["simulator_failures"] = (evidence.get("simulator_failures") or [])[:12]
            evidence["failure_test_summaries"] = (evidence.get("failure_test_summaries") or [])[:16]
            prompt_data["necessary_spec"] = str(prompt_data.get("necessary_spec") or "")[:3600]
        prompt = (
            f"Run-local patch attempt {attempt}. Apply only a minimal change justified by this run's failure evidence.\n\n"
            f"{json.dumps(prompt_data, ensure_ascii=False, indent=2)}\n\n"
            "The preflight_audit is a same-run RTL review of concrete source-level findings. Re-open the cited expressions in selected_current_rtl, determine which findings still exist after prior patches, and fix each confirmed defect that explains a current failure. Do not dismiss a source-level finding as speculative merely because Yosys also failed; Yosys and Icarus are independent. "
            "Review every hypothesis and validation goal in the brief, then address all of them in this single patch response. The critical_trace entries are same-run cycle-stamped RTL observations; use the earliest causal trace before downstream register/exit symptoms. The current packet's attempt_delta and attempt_history describe this run only: preserve prior_passed_tests, focus on newly failing or persistent checks, and do not repeat fixes whose checks now pass. If any previously passing suite regresses, explicitly identify the regression and repair it in the same patch; never trade an earlier pass for a new pass. Before returning, audit every changed module for undeclared identifiers and every changed port for all caller/instance connections. When a diagnostic names an unresolved identifier, do not replace it with another guessed name: either use a signal already declared in that module interface or update the declaration and every instantiation in files explicitly listed in the brief. If a required caller/callee file is absent from related_files, do not guess; when local Icarus preflight identifies it by an exact same-run Plan source location, add that file and update all implicated instance ports consistently. Prefer exact edits with an exact unique search snippet and replacement. Return changed files only; never copy unchanged RTL."
        )
        is_l1_cache = str(project.get("id") or "") == "rv32i5_cache"
        if is_l1_cache:
            prompt += (
                "\n\nL1 REQUIRED OUTPUT: repair only the supplied run-local earliest-cause brief and return only a JSON object with a files array of complete changed RTL files. "
                "Do not return edits/search/replace entries. Preserve every top-level interface and all unrelated logic. "
                + ("The current ICache failed its directed behavior gate: " + json.dumps(icache_preflight_errors[:8], ensure_ascii=False) + ". The waveform also proves mem_req_valid && mem_req_ready && mem_resp_valid are simultaneously 1. This interface has no mem_resp_ready, so consume this one-cycle response on the same rising edge even if the old pending bit is 0. A 16-byte line uses tag=addr[31:8], index=addr[7:4], word select=addr[3:2], and aligned base={addr[31:4],4'b0000}; refill addresses base,+4,+8,+12 map to word0..3. Present each word address before its handshake. The local micro-test checks all four word offsets hit with expected data after one refill. Do not edit IF or unrelated files until this ICache gate passes.\n" if same_cycle_refill else ("The current ICache passed the directed cache micro-test, including same-cycle response, backpressure address stability, 16-byte refill geometry, and all four word offsets. Do not select or modify rtl/icache.sv for those already-passed behaviors. Follow the selected run-local repair brief and patch only its non-cache causal files; address other explicitly failing checks together when they are independent.\n" if (same_cycle_trace and not icache_preflight_errors) else "Use l1_fetch_trace as cycle-level evidence and repair the earliest causal signal transition before downstream symptoms.\n"))
                + "Complete files are needed because exact text searches have repeatedly failed to match the selected current source."
            )
        event = self.runtime.begin_event("patch_agent", self.node_type, f"{self.title} · Round {attempt}", prompt, attempt)
        baseline_current = dict(current)
        last_error: ValueError | None = None
        payload: dict[str, Any] = {}
        changed: dict[str, str] = {}
        last_patch_response = ""
        base_prompt = prompt
        parse_limit = 3 if is_l1_cache else 4
        for parse_attempt in range(parse_limit):
            if parse_attempt:
                error_text = str(last_error or "previous response was rejected")
                if is_l1_cache and ("\u5b8c\u5168\u76f8\u540c" in error_text or "identical" in error_text.lower() or "no-op" in error_text.lower()):
                    correction = (
                        f"The previous response was rejected because it returned unchanged RTL: {error_text}. "
                        "Do not return the same file or copy its current contents. Re-read this attempt's repair_brief and failure_packet, "
                        "identify the earliest directly evidenced defect, and change the smallest selected module that actually owns it. "
                        "For this retry use the exact-edit schema {\"edits\":[{\"path\":\"...\",\"search\":\"exact current snippet\",\"replace\":\"corrected snippet\",\"reason\":\"failure evidence\"}],\"notes\":\"...\"}. "
                        "Every replacement must change executable logic, match once, and directly address a listed validation goal. Do not make comment-only edits."
                    )
                elif is_l1_cache and ("same-cycle" in error_text.lower() or "refill" in error_text.lower() or "icache" in error_text.lower()):
                    correction = (
                        f"Previous L1 I-cache patch was rejected by same-run compile/directed behavior: {error_text}. "
                        "Return only the complete-file schema {\"files\":[{\"path\":\"selected RTL path\",\"content\":\"complete changed RTL\"}],\"notes\":\"...\"}. "
                        "For a proven simultaneous request-accept/response pulse, consume mem_resp_data on that edge and do not leave refill_req_pending set. "
                        "Make the smallest evidence-based correction; never return unchanged files."
                    )
                elif is_l1_cache:
                    correction = (
                        f"Previous L1 patch was rejected: {error_text}. Re-read the current failure_packet and repair_brief. "
                        "Use exact edits for compile/source errors or complete changed files for a multi-line behavioral repair. "
                        "Do not change any RTL that is already identical to the current source. Make a real evidence-linked change in the smallest implicated module."
                    )
                elif "search" in error_text.lower() and ("match" in error_text.lower() or "found" in error_text.lower()):
                    correction = (
                        f"Previous exact edit failed source matching: {error_text}. Do not repeat exact edits. "
                        "Switch to the documented complete-file schema: "
                        "{\"files\":[{\"path\":\"exact selected path\",\"content\":\"complete changed RTL\"}],\"notes\":\"...\"}. "
                        "Return complete contents only for the smallest selected files that fix the cited failures. "
                    )
                else:
                    correction = (
                        f"Previous patch did not pass local schema/Icarus compile preflight: {error_text}. "
                        "Use the exact-edit schema: "
                        "{\"edits\":[{\"path\":\"...\",\"search\":\"exact unique current code\",\"replace\":\"corrected code\",\"reason\":\"failure evidence\"}],\"notes\":\"...\"}. "
                        "Copy each search block exactly from the supplied current source and ensure it occurs once. "
                    )
                correction += (
                    "Make an evidence-linked change and edit only these files: "
                    f"{selected}."
                )
                if last_patch_response:
                    correction += "\nThe rejected response is omitted; do not repeat its code or schema.\n"
                prompt = base_prompt + "\n\n" + correction
            try:
                patch_options = dict(self.MODEL_OPTIONS)
                if is_l1_cache:
                    patch_options["max_tokens"] = min(int(self.runtime.options.get("max_tokens", 60000)), 20000)
                result = self.runtime.call_model(event, prompt, PATCH_SYSTEM, model_options=patch_options, json_mode=True)
            except Exception as error:
                self.finish(event, "failed", error=str(error))
                raise
            last_patch_response = str(result.get("answer") or "")
            try:
                payload = extract_json_payload(last_patch_response)
                edit_warnings: list[str] = []
                if payload.get("edits"):
                    changed, edit_warnings = _apply_exact_edits(payload, current, selected)
                else:
                    changed = validate_patch_files(payload, plan)
                    if set(changed) - set(selected):
                        raise ValueError("Patch Agent 修改了 repair brief 范围之外的文件")
                proposed = changed
                changed = {p: c for p, c in proposed.items() if current.get(p) != c}
                if not changed:
                    no_op = [p for p in proposed if current.get(p) == proposed[p]]
                    raise ValueError("Patch Agent 返回内容与当前 RTL 完全相同：" + ", ".join(no_op))
                candidate = dict(current)
                candidate.update(changed)
                compile_files: dict[str, str] = {}
                for entry in manifest_entries:
                    if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                        continue
                    path = entry["path"]
                    if path in candidate:
                        compile_files[path] = candidate[path]
                    elif isinstance(entry.get("artifact"), str):
                        compile_files[path] = self.runtime.read_text_artifact(entry["artifact"])
                compile_errors = _iverilog_compile_errors(compile_files, project)
                if same_cycle_refill and "rtl/icache.sv" in candidate:
                    compile_errors.extend(_l1_icache_same_cycle_preflight(candidate["rtl/icache.sv"]))
                if compile_errors:
                    current.update(changed)
                    if same_cycle_refill and "rtl/icache.sv" in current:
                        geometry_repair = repair_l1_icache_geometry_from_preflight(
                            current["rtl/icache.sv"], compile_errors
                        )
                        if geometry_repair is not None:
                            current["rtl/icache.sv"] = geometry_repair
                            candidate["rtl/icache.sv"] = geometry_repair
                            compile_files["rtl/icache.sv"] = geometry_repair
                            guarded_errors = _iverilog_compile_errors(compile_files, project)
                            guarded_errors.extend(_l1_icache_same_cycle_preflight(geometry_repair))
                            if not guarded_errors:
                                changed = {path: content for path, content in current.items() if baseline_current.get(path) != content}
                                payload["notes"] = str(payload.get("notes") or "") + " SpecGuard applied exact L1 16-byte I-cache address geometry fixes after the run-local micro-test proved word-select offset 4 returned the wrong word; full compile and behavior gate passed."
                                last_error = None
                                break
                            compile_errors = guarded_errors
                    newly_implicated = _files_for_compile_errors(
                        compile_errors, combine_files(compile_files), set(modules)
                    )
                    newly_added = []
                    for path in newly_implicated:
                        if path not in selected and len(selected) < 12:
                            selected.append(path)
                            current[path] = compile_files[path]
                            baseline_current[path] = compile_files[path]
                            interfaces[path] = modules[path].get("interfaces", "")
                            newly_added.append(path)
                    last_error = ValueError("\n".join(compile_errors))
                    base_prompt += "\n\nCandidate RTL from the previous response (current source for the next patch):\n" + json.dumps(changed, ensure_ascii=False, indent=2)
                    if newly_added:
                        extra = {path: {"interface": interfaces[path], "current_rtl": current[path]} for path in newly_added}
                        base_prompt += "\n\nAdditional same-run Plan modules identified by exact Icarus source locations; these are now in scope:\n" + json.dumps(extra, ensure_ascii=False, indent=2)
                    continue
                current.update(changed)
                changed = {path: content for path, content in current.items() if baseline_current.get(path) != content}
                if edit_warnings:
                    payload["notes"] = str(payload.get("notes") or "") + " Partial exact-edit recovery: " + "; ".join(edit_warnings)
                last_error = None
                break
            except ValueError as error:
                last_error = error
        if last_error is not None:
            self.finish(event, "failed", error=str(last_error))
            raise ValueError(f"Patch Agent 返回无效补丁：{last_error}") from last_error
        next_entries = []
        changed_paths = set(changed)
        for entry in manifest_entries:
            if not isinstance(entry, dict) or entry.get("path") not in entry_by_path:
                continue
            path = entry["path"]
            content = changed.get(path)
            if content is not None:
                target = safe_project_path(self.runtime.run_dir, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
                version_ref = self.runtime.write_text_artifact(f"rtl_patch{attempt}/{Path(path).name}", content)
                artifact_ref = version_ref
                size = len(content.encode("utf-8"))
            else:
                artifact_ref = entry["artifact"]
                size = entry.get("bytes", 0)
            next_entries.append({"path": path, "artifact": artifact_ref, "bytes": size})
        manifest_ref_new = self.runtime.write_json_artifact(f"rtl_manifest_patch{attempt}.json", {"files": next_entries})
        self.finish(
            event,
            "info",
            response=f"最小补丁修改 {len(changed)} 个文件：" + "、".join(changed),
            changed_paths=list(changed),
            notes=str(payload.get("notes") or ""),
            input_repair_brief_artifact=brief_ref,
            output_rtl_manifest_artifact=manifest_ref_new,
        )
        return self.runtime.write_handoff(
            "patch_agent", "tester",
            {"attempt": attempt, "changed_paths": list(changed), "artifacts": {"spec": spec_ref, "plan": plan_ref, "rtl_manifest": manifest_ref_new, "failure_packet": packet_ref, "repair_brief": brief_ref}},
            attempt=attempt, label="Patch Agent → Tester: new RTL manifest",
        )
