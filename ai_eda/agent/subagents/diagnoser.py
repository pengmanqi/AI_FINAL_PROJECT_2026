"""Repair Diagnoser: turn a compact Tester failure packet into a structured brief."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import SubAgent
from .common import extract_json_payload
from .l1_memory import render_l1_memory


DIAGNOSER_SYSTEM = """You are Repair Diagnoser. Diagnose only; never write or propose RTL code.
Use only the supplied failure packet, module/interface catalog, and necessary Spec excerpt.
Separate observed evidence from hypotheses. Evidence must cite an exact packet field/value; do not turn wording such as “may be”, “could”, or “possible” into an observed fact.
For simulation_timeout with no trace/log progress, the only established fact is that the simulation exceeded its time limit. State that the root cause is undetermined from the packet and keep hypotheses explicitly tentative. A Yosys preflight result and the Icarus teacher simulation are independent validation channels: a Yosys parse or synthesis failure never invalidates, blocks, or supersedes Icarus results. Diagnose named simulator assertions and trace evidence even when yosys_preflight failed; report the simulation cause as undetermined only when the packet contains no actionable simulator evidence. For compile failures, treat compiler_errors and compiler_error_contexts as primary evidence: name the exact file, module, line, and unresolved symbol from the context, and never diagnose a warning/sorry message as an error when an explicit error line exists. Keep the related_files limited to the exact source module(s) implicated by these diagnostics.
Return JSON only: {\"root_cause_hypotheses\":[{\"cause\":string,\"confidence\":number,\"evidence\":[string],\"related_files\":[string],\"symbols\":[string]}],\"do_not_change\":[string],\"validation_goals\":[string]}.
List every independent root cause supported by this failure packet (up to five hypotheses). The packet may contain a preflight_audit from this same run: compare its source-level findings with the current Tester failures; preserve still-relevant critical findings for Patch Agent, and never claim a finding is fixed without later same-run verification. The packet may contain attempt_history and attempt_delta from this same run only: use them to identify newly passing checks, persistent failures, and regressions; do not repeat a resolved hypothesis as the current defect, and do not propose changes that undo prior passing tests. When prior attempts timed out but the current attempt reached named checks, treat the current named failures as stronger evidence than earlier timeout guesses. Treat simulator_failures, failure_test_summaries, critical_trace, l1_fetch_trace, attempt_delta, attempt_history, last_progress, and yosys_preflight as required evidence when present. Use the earliest cycle-stamped PC/valid/cache/retire divergence as the causal anchor, and treat later x-register/exit_code failures as downstream symptoms: distinguish simulation stalls from Yosys-0.9 parse/hierarchy failures, group repeated assertions by cause, preserve each distinct assertion class, and connect every independent actionable issue to exact tests/files/symbols where evidence permits. Do not collapse distinct failed assertions into a timeout-only diagnosis. Include directly implicated files (up to six per hypothesis). If a repair needs a new or changed internal port/signal, also include every declaring and instantiating module file from the catalog so the interface can be updated consistently. Never suggest an undeclared identifier as a replacement. Make the brief compact but complete enough for one bundled repair round.
"""


def _validate_brief(value: dict[str, Any], modules: list[dict[str, Any]]) -> dict[str, Any]:
    allowed = {item["file"] for item in modules if isinstance(item, dict) and isinstance(item.get("file"), str)}
    hypotheses = value.get("root_cause_hypotheses")
    if not isinstance(hypotheses, list) or not hypotheses:
        raise ValueError("Diagnoser brief 缺少 root_cause_hypotheses")
    clean_hypotheses = []
    for item in hypotheses[:5]:
        if not isinstance(item, dict) or not str(item.get("cause") or "").strip():
            raise ValueError("Diagnoser hypothesis 缺少 cause")
        related = item.get("related_files") or []
        if not isinstance(related, list) or not related:
            raise ValueError("Diagnoser hypothesis 缺少 related_files")
        related = list(dict.fromkeys(str(path).replace("\\", "/") for path in related))
        if any(path not in allowed for path in related):
            raise ValueError("Diagnoser brief 引用了 Plan 之外的文件")
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        clean_hypotheses.append({
            "cause": str(item["cause"])[:1200],
            "confidence": confidence,
            "evidence": [str(x)[:500] for x in (item.get("evidence") or [])[:8]],
            "related_files": related[:6],
            "symbols": [str(x)[:160] for x in (item.get("symbols") or [])[:12]],
        })
    goals = value.get("validation_goals") or []
    if not isinstance(goals, list) or not goals:
        raise ValueError("Diagnoser brief 缺少 validation_goals")
    return {
        "schema_version": 1,
        "root_cause_hypotheses": clean_hypotheses,
        "do_not_change": [str(x)[:500] for x in (value.get("do_not_change") or [])[:12]],
        "validation_goals": [str(x)[:500] for x in goals[:12]],
    }


def _compact_failure_context(packet: dict[str, Any]) -> dict[str, Any]:
    """Keep causal evidence and same-run deltas; omit repeated/raw log payloads."""
    def clipped(value: Any, limit: int = 420) -> str:
        return str(value or "")[:limit]

    compact: dict[str, Any] = {
        "attempt": packet.get("attempt"),
        "failure_stage": packet.get("failure_stage"),
        "timed_out": packet.get("timed_out"),
        "timeout_seconds": packet.get("timeout_seconds"),
        "summary": clipped(packet.get("summary"), 1600),
        "failed_checks": packet.get("failed_checks", [])[:24] if isinstance(packet.get("failed_checks"), list) else [],
        "first_mismatches": packet.get("first_mismatches", [])[:16] if isinstance(packet.get("first_mismatches"), list) else [],
        "simulator_failures": [clipped(x.get("assertion"), 300) for x in packet.get("simulator_failures", [])[:16] if isinstance(x, dict)],
        "failure_test_summaries": packet.get("failure_test_summaries", [])[:24] if isinstance(packet.get("failure_test_summaries"), list) else [],
        "compiler_errors": packet.get("compiler_errors", [])[:12] if isinstance(packet.get("compiler_errors"), list) else [],
        "critical_trace": packet.get("critical_trace", [])[-12:] if isinstance(packet.get("critical_trace"), list) else [],
        "attempt_delta": packet.get("attempt_delta"),
        "attempt_history": packet.get("attempt_history", [])[-3:] if isinstance(packet.get("attempt_history"), list) else [],
        "prior_passed_tests": packet.get("prior_passed_tests", [])[:32] if isinstance(packet.get("prior_passed_tests"), list) else [],
        "last_progress": packet.get("last_progress", [])[-4:] if isinstance(packet.get("last_progress"), list) else [],
        "l1_fetch_trace": packet.get("l1_fetch_trace"),
        "yosys_preflight": packet.get("yosys_preflight"),
    }
    spec_excerpt = packet.get("necessary_spec")
    if spec_excerpt:
        compact["necessary_spec"] = clipped(spec_excerpt, 3600)
    audit = packet.get("preflight_audit")
    if isinstance(audit, dict):
        memory = audit.get("memory_preflight") or {}
        findings = memory.get("findings", []) if isinstance(memory, dict) else []
        compact["preflight_findings"] = findings[:16] if isinstance(findings, list) else []
    return compact


class RepairDiagnoserAgent(SubAgent):
    name = "diagnoser"
    title = "05 · Repair Diagnoser"
    node_type = "diagnoser"
    MODEL_OPTIONS = {"thinking": False}

    def run(self, tester_handoff: Path, attempt: int) -> Path:
        incoming = self.runtime.read_handoff(tester_handoff)["payload"]
        artifacts = incoming.get("artifacts") or {}
        packet_ref = artifacts.get("failure_packet")
        plan_ref = artifacts.get("plan")
        spec_ref = artifacts.get("spec")
        if not all(isinstance(ref, str) for ref in (packet_ref, plan_ref, spec_ref)):
            raise ValueError("Tester → Diagnoser handoff 缺少 failure_packet、Plan 或 Spec")
        packet = self.runtime.read_json_artifact(packet_ref)
        plan = self.runtime.read_json_artifact(plan_ref)
        if not isinstance(packet, dict) or not isinstance(plan, dict):
            raise ValueError("Diagnoser 输入 artifact 格式无效")
        catalog = [{"name": m.get("name"), "file": m.get("file"), "interfaces": m.get("interfaces")} for m in plan.get("modules", []) if isinstance(m, dict)]
        prompt = (
            f"Run-local repair attempt {attempt}. Diagnose, do not patch.\n\n"
            f"Failure packet (compact evidence projection):\n{json.dumps(_compact_failure_context(packet), ensure_ascii=False, indent=2)}\n\n"
            f"Module/interface catalog:\n{json.dumps(catalog, ensure_ascii=False, indent=2)}\n\n"
            + (f"Relevant cross-run abstract failure memory (no RTL):\n{render_l1_memory(json.dumps(packet, ensure_ascii=False))}\n\n" if "cache" in json.dumps(catalog).lower() else "")
            + "Return a concise structured repair brief. Distinguish facts from hypotheses; include only files/symbols supported by evidence."
        )
        event = self.runtime.begin_event("diagnoser", self.node_type, f"{self.title} · Round {attempt}", prompt, attempt)
        try:
            result: dict[str, Any] = {}
            brief: dict[str, Any] | None = None
            retry_prompt = prompt
            last_format_error: Exception | None = None
            for format_attempt in range(3):
                result = self.runtime.call_model(
                    event, retry_prompt, DIAGNOSER_SYSTEM, model_options=self.MODEL_OPTIONS, json_mode=True
                )
                try:
                    brief = _validate_brief(
                        extract_json_payload(result.get("answer") or ""), catalog
                    )
                    break
                except (ValueError, TypeError) as error:
                    last_format_error = error
                    retry_prompt = (
                        prompt
                        + "\n\nYour previous JSON was rejected: " + str(error)
                        + "\nReturn valid JSON with root_cause_hypotheses, do_not_change, and validation_goals. "
                          "Every hypothesis MUST have a non-empty related_files array containing exact file paths from this catalog: "
                        + json.dumps([item.get("file") for item in catalog], ensure_ascii=False)
                        + ". Include evidence and at least one validation goal. Do not omit required fields."
                    )
            if brief is None:
                raise ValueError(f"Diagnoser could not produce a valid repair brief after 3 attempts: {last_format_error}")
        except Exception as error:
            self.finish(event, "failed", error=str(error), input_failure_packet_artifact=packet_ref)
            raise
        brief_ref = self.runtime.write_json_artifact(f"repair_brief_attempt{attempt}.json", brief)
        self.finish(event, "info", response=json.dumps(brief, ensure_ascii=False, indent=2), repair_brief=brief, input_failure_packet_artifact=packet_ref, output_repair_brief_artifact=brief_ref)
        return self.runtime.write_handoff(
            "diagnoser", "patch_agent",
            {"attempt": attempt, "artifacts": {"spec": spec_ref, "plan": plan_ref, "rtl_manifest": artifacts.get("rtl_manifest"), "failure_packet": packet_ref, "repair_brief": brief_ref}},
            attempt=attempt, label="Repair Diagnoser → Patch Agent: scoped repair brief",
        )
