"""Tester 子 Agent：编译项目、运行教师 TB、评估面积 / 功耗。"""

from __future__ import annotations

from pathlib import Path
from collections import Counter
import re
import subprocess

from ai_eda.agent.projects import get_project
from ai_eda.agent.reporting import compact_report
from ai_eda.rtl.runner import save_report, test_rtl

from .base import SubAgent
from .common import combine_files, report_feedback, report_summary, trace_mismatches
from .l1_memory import record_l1_failure_observation, record_l1_success_observation
from .l1_trace import extract_l1_fetch_trace
from .l1_preflight import repair_l1_pipeline_integration


def _necessary_spec_excerpt(spec: str, report: dict, limit: int = 4200) -> str:
    text = " ".join(str(item.get("name") or "") + " " + str(item.get("detail") or "") for item in (report.get("checks") or []) if isinstance(item, dict))
    text += " " + " ".join(trace_mismatches(report)) + " " + str(report.get("stderr") or "")[-1200:]
    tokens = {word.lower() for word in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text)}
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", spec) if part.strip()]
    selected = [part for part in paragraphs if any(token in part.lower() for token in tokens)]
    if not selected:
        selected = paragraphs[:4]
    result = "\n\n".join(selected)
    return result[:limit]


def _compiler_error_contexts(report: dict, plan: dict, extra_diagnostics: str = "", limit: int = 6) -> dict:
    """Map Icarus diagnostics in the combined RTL back to current-run modules."""
    import re

    stderr = str(report.get("stderr") or "") + "\n" + extra_diagnostics
    errors = [line.strip() for line in stderr.splitlines() if re.search(r"\berror:|definition conflicts|syntax error|unable to bind|failed to evaluate event expression", line, re.I)]
    rtl_path = Path(str(report.get("rtl_path") or ""))
    source_lines = rtl_path.read_text(encoding="utf-8", errors="replace").splitlines() if rtl_path.is_file() else []
    module_by_file = {str(item.get("file")): str(item.get("name")) for item in (plan.get("modules") or []) if isinstance(item, dict)}
    contexts = []
    for diagnostic in errors[:limit]:
        match = re.search(r"\.sv:(\d+):", diagnostic)
        if not match:
            contexts.append({"diagnostic": diagnostic})
            continue
        line_no = int(match.group(1))
        module_name = None
        file_name = None
        for index in range(min(line_no, len(source_lines)) - 1, -1, -1):
            marker = re.match(r"\s*//\s*file:\s*(.+?\.sv)\s*$", source_lines[index])
            if marker:
                file_name = marker.group(1)
                module_name = module_by_file.get(file_name)
                break
        lo, hi = max(1, line_no - 5), min(len(source_lines), line_no + 5)
        contexts.append({
            "diagnostic": diagnostic,
            "generated_line": line_no,
            "module": module_name,
            "file": file_name,
            "context": "\n".join(f"{n}: {source_lines[n-1]}" for n in range(lo, hi + 1)) if source_lines else "",
        })
    return {"exact_errors": errors[:limit], "source_contexts": contexts}



def _yosys_preflight(rtl_path: Path, top_module: str | None) -> dict:
    """Check Yosys-0.9 parse/hierarchy/process compatibility without computing PPA."""
    if not isinstance(top_module, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", top_module):
        return {"status": "unavailable", "reason": "invalid or missing top_module"}
    script = f"read_verilog -sv {rtl_path}; hierarchy -check -top {top_module}; proc; flatten; opt; check -assert"
    try:
        result = subprocess.run(
            ["yosys", "-Q", "-p", script], text=True, capture_output=True,
            timeout=20, check=False,
        )
    except FileNotFoundError:
        return {"status": "unavailable", "reason": "yosys executable not found"}
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout if isinstance(error.stdout, str) else (error.stdout or b"").decode("utf-8", "replace")
        stderr = error.stderr if isinstance(error.stderr, str) else (error.stderr or b"").decode("utf-8", "replace")
        return {"status": "timeout", "return_code": None, "errors": [], "log_excerpt": (stdout + "\n" + stderr)[-2400:]}
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    errors = [line.strip() for line in output.splitlines() if re.search(r"\bERROR:", line, re.I)]
    return {
        "status": "passed" if result.returncode == 0 and not errors else "failed",
        "return_code": result.returncode,
        "errors": errors[:12],
        "log_excerpt": output[-2400:],
    }


def _attempt_snapshot(report: dict, test_summaries: list[dict], attempt: int) -> dict:
    checks_by_test = Counter(
        str(item.get("name") or "unknown")
        for item in (report.get("checks") or [])
        if isinstance(item, dict)
    )
    passed_tests = sorted(item["test"] for item in test_summaries if item.get("passed"))
    failed_tests = set(checks_by_test)
    failed_tests.discard("simulation_timeout")
    failed_tests.update(item["test"] for item in test_summaries if not item.get("passed"))
    progress = []
    progress_tests = set()
    for line in str(report.get("stdout") or "").splitlines():
        if "AI_EDA_TRACE|" in line:
            progress.append(line.strip()[-420:])
            match = re.search(r"AI_EDA_TRACE\|cycle=\d+\|test=([^|]+)", line)
            if match:
                progress_tests.add(match.group(1))
    return {
        "attempt": attempt,
        "stage": report.get("stage"),
        "timed_out": bool(report.get("timed_out")),
        "passed": bool(report.get("passed")),
        "passed_tests": passed_tests[:32],
        "failed_tests": sorted(failed_tests)[:48],
        "failure_counts_by_test": dict(checks_by_test.most_common(32)),
        "test_suites": [
            {"name": item.get("name"), "passed": item.get("passed"), "skipped": item.get("skipped")}
            for item in (report.get("test_suites") or []) if isinstance(item, dict)
        ][:8],
        "last_progress": progress[-4:],
        "progress_tests": sorted(progress_tests)[-8:],
    }


def _attempt_delta(previous: dict | None, current: dict) -> dict:
    if not isinstance(previous, dict):
        return {"available": False, "note": "No earlier Tester result in this run."}
    prior_passed = set(previous.get("passed_tests") or [])
    prior_failed = set(previous.get("failed_tests") or [])
    current_passed = set(current.get("passed_tests") or [])
    current_failed = set(current.get("failed_tests") or [])
    return {
        "available": True,
        "previous_attempt": previous.get("attempt"),
        "newly_passed": sorted(current_passed - prior_passed),
        "still_failing": sorted(current_failed & prior_failed),
        "newly_failing_or_regressed": sorted(current_failed - prior_failed),
        "previously_passed_now_failing": sorted(prior_passed & current_failed),
        "previous_timeout": previous.get("timed_out"),
        "current_timeout": current.get("timed_out"),
        "previous_stage": previous.get("stage"),
        "current_stage": current.get("stage"),
        "suite_status_changed": previous.get("test_suites") != current.get("test_suites"),
    }


def _failure_packet(report: dict, spec: str, plan: dict, report_ref: str, attempt: int, yosys_preflight: dict | None = None, previous_packet: dict | None = None, preflight_audit: dict | None = None) -> dict:
    checks = [item for item in (report.get("checks") or []) if isinstance(item, dict)]
    modules = [
        {"name": item.get("name"), "file": item.get("file"), "interfaces": item.get("interfaces")}
        for item in (plan.get("modules") or []) if isinstance(item, dict)
    ]
    compiler_diagnostics = _compiler_error_contexts(report, plan, str((yosys_preflight or {}).get("log_excerpt") or ""))
    stdout = str(report.get("stdout") or "")
    observed = Counter(
        match.group(1).strip()
        for line in stdout.splitlines()
        if (match := re.match(r"\s*CHECK:\s*(.+?)\s*$", line))
    )
    simulator_failures = [
        {"assertion": text[:500], "count": count}
        for text, count in observed.most_common(40)
    ]
    # Keep diagnostic evidence representative: repeated instances of the same
    # assertion used to fill the packet and hide independent root-cause classes.
    unique_checks = []
    seen_checks = set()
    for item in checks:
        key = (str(item.get("name") or ""), str(item.get("detail") or ""))
        if key not in seen_checks:
            seen_checks.add(key)
            unique_checks.append(item)
    test_summaries = []
    critical_trace = []
    seen_trace_keys = set()
    for line in stdout.splitlines():
        if "AI_EDA_TRACE|" in line and any(token in line.lower() for token in ("retire", "imem", "dmem", "cache", "halted", "check_")):
            test_match = re.search(r"test=([^|]+)", line)
            event_match = re.search(r"event=([^|]+)", line)
            key = (test_match.group(1) if test_match else "", event_match.group(1) if event_match else "", line.split("|detail=", 1)[-1][:120])
            if key not in seen_trace_keys:
                seen_trace_keys.add(key)
                critical_trace.append(line.strip()[-420:])
        match = re.search(
            r"AI_EDA_TRACE\|cycle=(\d+)\|test=([^|]+)\|event=test_end\|.*?detail=checks=(\d+)_failures=(\d+)_cycles=(\d+)_ok=(\d+)",
            line,
        )
        if match:
            test_summaries.append({
                "test": match.group(2), "checks": int(match.group(3)),
                "failures": int(match.group(4)), "cycles": int(match.group(5)),
                "passed": match.group(6) == "1",
            })
    current_snapshot = _attempt_snapshot(report, test_summaries, attempt)
    previous_history = previous_packet.get("attempt_history", []) if isinstance(previous_packet, dict) else []
    if not isinstance(previous_history, list):
        previous_history = []
    previous_snapshot = previous_history[-1] if previous_history and isinstance(previous_history[-1], dict) else None
    if previous_snapshot is None and isinstance(previous_packet, dict):
        previous_snapshot = _attempt_snapshot(previous_packet, previous_packet.get("failure_test_summaries") or [], int(previous_packet.get("attempt") or max(1, attempt - 1)))
    attempt_history = (previous_history + [current_snapshot])[-5:]
    return {
        "schema_version": 1,
        "attempt": attempt,
        "preflight_audit": preflight_audit or {"status": "not_provided"},
        "attempt_delta": _attempt_delta(previous_snapshot, current_snapshot),
        "attempt_history": attempt_history,
        "last_progress": current_snapshot["last_progress"],
        "prior_passed_tests": previous_snapshot.get("passed_tests", []) if previous_snapshot else [],
        "failure_stage": report.get("stage"),
        "summary": report_summary(report),
        "timed_out": bool(report.get("timed_out")),
        "timeout_seconds": report.get("timeout_seconds"),
        "first_mismatches": trace_mismatches(report)[:8],
        "failed_checks": unique_checks[:24],
        "simulator_failures": simulator_failures,
        "critical_trace": critical_trace[:24],
        "failure_test_summaries": test_summaries[:32],
        "compiler_log_excerpt": str(report.get("stderr") or "")[-2200:],
        "compiler_errors": compiler_diagnostics["exact_errors"],
        "yosys_preflight": {key: value for key, value in (yosys_preflight or {"status": "not_run"}).items() if key != "log_excerpt"},
        "compiler_error_contexts": compiler_diagnostics["source_contexts"],
        "simulator_log_excerpt": str(report.get("stdout") or "")[-1800:],
        "candidate_modules": modules,
        "necessary_spec": _necessary_spec_excerpt(spec, report),
        "source_report_artifact": report_ref,
    }



class TesterAgent(SubAgent):
    name = "tester"
    title = "04 · Tester"
    node_type = "tester"

    def run(self, input_handoff: Path, attempt: int) -> Path:
        incoming = self.runtime.read_handoff(input_handoff)["payload"]
        artifacts = incoming.get("artifacts") or {}
        spec_ref = artifacts.get("spec")
        plan_ref = artifacts.get("plan")
        manifest_ref = artifacts.get("rtl_manifest")
        preflight_audit_ref = artifacts.get("preflight_audit")
        preflight_audit = self.runtime.read_json_artifact(preflight_audit_ref) if isinstance(preflight_audit_ref, str) else None
        if not all(isinstance(ref, str) for ref in (spec_ref, plan_ref, manifest_ref)):
            raise ValueError("Tester 输入缺少 Spec、Plan 或 RTL manifest artifact")
        plan = self.runtime.read_json_artifact(plan_ref)
        manifest = self.runtime.read_json_artifact(manifest_ref)
        if not isinstance(plan, dict):
            raise ValueError("Plan artifact 格式无效")
        entries = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(entries, list) or not entries:
            raise ValueError("RTL manifest 格式无效")
        files: dict[str, str] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not isinstance(entry.get("artifact"), str):
                raise ValueError("RTL manifest 含有无效文件引用")
            files[entry["path"]] = self.runtime.read_text_artifact(entry["artifact"])
        combined_ref = self.runtime.write_text_artifact(
            f"generated_attempt{attempt}.sv", combine_files(files)
        )
        combined_path = self.runtime.run_dir / combined_ref
        tester_dir = self.runtime.run_dir / f"tester-{attempt:02d}"
        tester_dir.mkdir(exist_ok=True)
        prompt = (
            f"Round {attempt}: compile {len(files)} project files and run the fixed teacher TB; "
            "generate power activity and synthesized area as well."
        )
        event = self.runtime.begin_event(
            "tester", self.node_type, f"{self.title} · Round {attempt}", prompt, attempt
        )
        project = self.runtime.options.get("project") or get_project()
        report = test_rtl(
            task_name=project["task_name"],
            testbench_path=project["testbench_path"],
            testbench_top=project["testbench_top"],
            rtl_path=combined_path,
            power_testbench_path=project["power_testbench_path"],
            power_testbench_top=project["power_testbench_top"],
            expected_cpu_level=project.get("expected_cpu_level"),
            rtl_top_module=plan.get("top_module"),
            timeout_seconds=int(project.get("timeout_seconds", 20)),
            run_dir=tester_dir,
        )
        self.check_cancel()
        report_path = save_report(tester_dir, report)
        self.save_context(
            attempts=int(self.context.get("attempts", 0)) + 1,
            plan_ref=plan_ref,
            rtl_manifest_ref=manifest_ref,
        )
        report_ref = self.runtime.artifact_ref(report_path)
        packet_ref = None
        if report.get("passed") and str(project.get("id") or "") == "rv32i5_cache":
            audit = self.runtime.read_json_artifact(preflight_audit_ref) if isinstance(preflight_audit_ref, str) else {}
            record_l1_success_observation(self.runtime.run_dir.name, attempt, audit if isinstance(audit, dict) else {})
        if not report.get("passed"):
            spec_text = self.runtime.read_text_artifact(spec_ref)
            yosys_preflight = _yosys_preflight(combined_path, plan.get("top_module"))
            previous_packet_ref = artifacts.get("failure_packet")
            previous_packet = self.runtime.read_json_artifact(previous_packet_ref) if isinstance(previous_packet_ref, str) else None
            packet = _failure_packet(report, spec_text, plan, report_ref, attempt, yosys_preflight, previous_packet, preflight_audit)
            if str(project.get("id") or "") == "rv32i5_cache":
                packet["l1_fetch_trace"] = extract_l1_fetch_trace(tester_dir / "activity.vcd")
                _audited, packet["rtl_integration_audit"] = repair_l1_pipeline_integration(files)
                packet["cross_run_memory_observation"] = record_l1_failure_observation(
                    self.runtime.run_dir.name, attempt, packet
                )
            packet_ref = self.runtime.write_json_artifact(f"failure_packet_attempt{attempt}.json", packet)
        self.finish(
            event,
            "passed" if report.get("passed") else "failed",
            response=report_summary(report),
            report=compact_report(report, report_ref),
            feedback=report_feedback(report, project_id=project.get("id")),
            output_report_artifact=report_ref,
            output_failure_packet_artifact=packet_ref,
        )
        target = "summary" if report.get("passed") else "diagnoser"
        label = "Tester → Summary: final report artifact" if report.get("passed") else "Tester → Repair Diagnoser: compact failure packet"
        return self.runtime.write_handoff(
            "tester",
            target,
            {
                "attempt": attempt,
                "summary": report_summary(report),
                "artifacts": {
                    "spec": spec_ref,
                    "plan": plan_ref,
                    "rtl_manifest": manifest_ref,
                    **({"preflight_audit": preflight_audit_ref} if isinstance(preflight_audit_ref, str) else {}),
                    "report": report_ref,
                    **({"failure_packet": packet_ref} if packet_ref else {}),
                    "combined_rtl": combined_ref,
                },
            },
            attempt=attempt,
            label=label,
        )
