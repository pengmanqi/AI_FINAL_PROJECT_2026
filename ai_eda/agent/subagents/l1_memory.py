"""Cross-run L1 failure memory: stores abstract rules and failure summaries, never RTL."""
from __future__ import annotations
import fcntl
import json
import re
import os
from pathlib import Path
from typing import Any

_MEMORY_PATH = Path(__file__).resolve().parents[1] / "l1_failure_memory.json"


def _load() -> dict[str, Any]:
    try:
        value = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _rules() -> list[dict[str, Any]]:
    return [r for r in _load().get("rules", []) if isinstance(r, dict)]


def render_l1_memory(context: str = "", *, limit: int = 4, include_observations: bool = True) -> str:
    """Return compact trigger-relevant cross-run rules and anonymized observations."""
    text = context.lower()
    rules = _rules()
    selected = [r for r in rules if not text or any(str(t).lower() in text for t in r.get("triggers", []))]
    if text:
        order = {str(r.get("id")): i for i, r in enumerate(selected)}
        selected.sort(key=lambda r: (
            -sum(1 for trigger in r.get("triggers", []) if str(trigger).lower() in text),
            order.get(str(r.get("id")), 0),
        ))
    if not selected and not text:
        selected = [r for r in rules if r.get("id") in {"if_response_conservation", "pipeline_valid_consumption", "top_level_control_wiring", "forwarding_age_order", "cache_refill_accounting", "retire_and_halt_order"}]
    lines = [
        "Cross-run L1 failure memory (abstract contracts only; never reuse prior RTL).",
        "These are recurring hypotheses/checks, not proof of the current run's defect.",
    ]
    chosen_ids = set()
    for rule in selected[:limit]:
        chosen_ids.add(rule.get("id"))
        lines.append(f"- {rule.get('id')}: {rule.get('summary')}")
        lines.extend(f"  - {item}" for item in rule.get("checks", [])[:4])
    observations = _load().get("observations", []) if include_observations else []
    matched = [o for o in observations if isinstance(o, dict) and chosen_ids.intersection(o.get("rule_ids", []))]
    latest_by_run = {}
    for obs in matched:
        latest_by_run[str(obs.get("run_id") or "unknown")] = obs
    for obs in list(latest_by_run.values())[-3:]:
        tests = ", ".join(obs.get("failed_tests", [])[:5])
        checks = "; ".join(obs.get("assertion_classes", [])[:3])
        lines.append(f"- Recent observation {obs.get('run_id')} round {obs.get('attempt')}: outcome={obs.get('outcome', 'failed')}, stage={obs.get('stage')}, timeout={obs.get('timed_out')}, tests=[{tests}], checks=[{checks}], source_repairs={obs.get('source_repairs', [])}.")
    return "\n".join(lines)


def record_l1_failure_observation(run_id: str, attempt: int, packet: dict[str, Any]) -> dict[str, Any]:
    """Persist compact failure facts only; the memory schema explicitly excludes RTL/log blobs."""
    rules = _rules()
    trace = packet.get("l1_fetch_trace") if isinstance(packet.get("l1_fetch_trace"), dict) else {}
    samples = trace.get("samples") if isinstance(trace.get("samples"), list) else []
    same_cycle_response = any(
        str(row.get("ic_mem_req_valid_inner")) == "1"
        and str(row.get("ic_mem_resp_valid_inner")) == "1"
        for row in samples if isinstance(row, dict)
    )
    searchable = json.dumps({
        "same_cycle_req_resp": same_cycle_response,
        "summary": packet.get("summary"),
        "failure_stage": packet.get("failure_stage"),
        "timed_out": packet.get("timed_out"),
        "checks": packet.get("failed_checks"),
        "simulator_failures": packet.get("simulator_failures"),
        "tests": packet.get("failure_test_summaries"),
    }, ensure_ascii=False).lower()
    rule_ids = [r.get("id") for r in rules if any(str(t).lower() in searchable for t in r.get("triggers", []))]
    failed_tests = []
    for item in packet.get("failure_test_summaries", []):
        if isinstance(item, dict) and not item.get("passed"):
            name = str(item.get("test") or "")
            if name and name not in failed_tests:
                failed_tests.append(name)
    assertion_classes = []
    for item in packet.get("simulator_failures", []):
        if isinstance(item, dict):
            name = str(item.get("assertion") or "").strip()
            if name and name not in assertion_classes:
                assertion_classes.append(name[:180])
    if same_cycle_response and "same_cycle_req_resp_on_cache_accept" not in assertion_classes:
        assertion_classes.insert(0, "same_cycle_req_resp_on_cache_accept")
    record = {
        "run_id": str(run_id),
        "attempt": int(attempt),
        "outcome": "failed",
        "source_repairs": [str(x.get("action") or "") for x in ((packet.get("preflight_audit") or {}).get("pipeline_integration_audit") or {}).get("repairs", []) if isinstance(x, dict)][:8],
        "stage": str(packet.get("failure_stage") or "unknown"),
        "timed_out": bool(packet.get("timed_out")),
        "failed_tests": failed_tests[:12],
        "assertion_classes": assertion_classes[:8],
        "rule_ids": rule_ids[:8],
    }
    lock_path = _MEMORY_PATH.with_suffix(".lock")
    _MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = _load()
        observations = data.setdefault("observations", [])
        if not isinstance(observations, list):
            observations = data["observations"] = []
        identity = (record["run_id"], record["attempt"])
        existing = next((item for item in observations if isinstance(item, dict) and (item.get("run_id"), item.get("attempt")) == identity), None)
        if existing is None:
            observations.append(record)
        else:
            for field in ("failed_tests", "assertion_classes", "rule_ids"):
                existing[field] = list(dict.fromkeys([*(record.get(field) or []), *(existing.get(field) or [])]))[:16]
            existing["stage"] = record["stage"]
            existing["timed_out"] = record["timed_out"]
        data["observations"] = observations[-100:]
        temp = _MEMORY_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, _MEMORY_PATH)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return record


def build_l1_memory_preflight(files: dict[str, str], plan: dict[str, Any]) -> dict[str, Any]:
    """Deterministic structural checks before teacher TB; these do not prove functionality."""
    rules = _rules()
    modules = {m.get("name"): m for m in plan.get("modules", []) if isinstance(m, dict)}
    by_name: dict[str, str] = {}
    for name, module in modules.items():
        path = module.get("file")
        if isinstance(path, str) and path in files:
            by_name[str(name)] = files[path]
    findings: list[dict[str, str]] = []
    def warn(code: str, message: str, file_name: str) -> None:
        findings.append({"severity": "warning", "check": code, "file": str(modules.get(file_name, {}).get("file") or file_name), "message": message})

    for required in ("rv32i5", "if_stage", "icache", "dcache", "id_stage", "ex_stage", "mem_stage", "wb_stage"):
        if required not in by_name:
            findings.append({"severity": "warning", "check": "planned_module_missing", "file": required, "message": f"Plan/Coder manifest has no generated {required} module."})
    if_stage = by_name.get("if_stage", "")
    if if_stage:
        has_response_ready = bool(re.search(r"(?:cpu|icache)_resp_ready", if_stage, re.I))
        has_buffer = bool(re.search(r"skid|response_buffer|resp_buf", if_stage, re.I))
        if not has_response_ready and not has_buffer:
            warn("if_response_can_overwrite", "No response-ready port or recognizable response buffer; verify pulse conservation under stall.", "if_stage")
        if not re.search(r"req_pc|request_pc|saved_pc", if_stage, re.I):
            warn("if_request_pc_not_saved", "No recognizable saved request-PC state; verify response PC pairing.", "if_stage")
        if not re.search(r"stall", if_stage, re.I):
            warn("if_stall_contract_missing", "IF stage has no recognizable stall control; verify IF/ID stability.", "if_stage")
    icache = by_name.get("icache", "")
    if icache:
        if not re.search(r"refill|fill", icache, re.I):
            warn("icache_refill_missing", "No recognizable refill state/path.", "icache")
        if not re.search(r"127\s*:\s*96|\[3\]", icache):
            warn("icache_word3_unverified", "Could not identify fourth-word installation; review 4-word line mapping.", "icache")
        if not re.search(r"req_wsel|saved.*offset|saved.*word|word_sel", icache, re.I):
            warn("icache_saved_offset_unverified", "Could not identify saved requested-word offset.", "icache")
    dcache = by_name.get("dcache", "")
    if dcache:
        if not re.search(r"write.?alloc", dcache, re.I) and not re.search(r"ST_REFILL|refill", dcache, re.I):
            warn("dcache_write_allocate_unverified", "Could not identify write-allocate miss path.", "dcache")
        if not re.search(r"be|byte", dcache, re.I):
            warn("dcache_byte_merge_unverified", "Could not identify byte-enable store merge logic.", "dcache")
    mem_stage = by_name.get("mem_stage", "")
    required_mem_state = (
        "mem_pc_q", "mem_pc_plus4_q", "mem_insn_q", "mem_rd_q", "mem_reg_write_q",
        "mem_is_ecall_q", "mem_is_branch_q", "mem_is_jal_q", "mem_is_jalr_q", "mem_is_lui_q", "mem_is_auipc_q",
    )
    missing_mem_state = [name for name in required_mem_state if not re.search(
        r"\b(?:logic|reg|wire)\b[^;]*\b" + re.escape(name) + r"\b", mem_stage
    )]
    if missing_mem_state:
        warn("teacher_tb_mem_stage_visibility",
             "Teacher TB observes these u_mem pipeline fields hierarchically; declare and drive them as real held MEM-stage state, not dummy wires: " + ", ".join(missing_mem_state),
             "mem_stage")
    return {
        "schema_version": 1,
        "kind": "deterministic_memory_preflight",
        "scope": "fresh RTL and Plan from this run only; no historical RTL read or reused",
        "findings": findings,
        "memory_rules": [r["id"] for r in rules],
        "memory_context": render_l1_memory(),
        "note": "Lexical checks identify review targets only; they do not prove cache functionality or replace Icarus teacher TB.",
    }



def record_l1_success_observation(run_id: str, attempt: int, preflight_audit: dict[str, Any] | None = None) -> dict[str, Any]:
    """Record a passing outcome plus abstract current-run repairs; never store RTL."""
    audit = (preflight_audit or {}).get("pipeline_integration_audit") or {}
    repairs = [str(x.get("action") or "") for x in audit.get("repairs", []) if isinstance(x, dict)]
    ids = []
    joined = " ".join(repairs).lower()
    for token, rule_id in (("if/id", "pipeline_valid_consumption"), ("redirect", "top_level_control_wiring"),
                           ("flush", "top_level_control_wiring"), ("x10", "top_level_control_wiring"),
                           ("forward", "forwarding_age_order"), ("cache", "cache_refill_accounting")):
        if token in joined and rule_id not in ids:
            ids.append(rule_id)
    record = {"run_id": str(run_id), "attempt": int(attempt), "outcome": "passed",
              "stage": "teacher_tb", "timed_out": False, "failed_tests": [],
              "assertion_classes": ["fixed Teacher TB passed"], "rule_ids": ids[:8],
              "source_repairs": repairs[:8]}
    lock_path = _MEMORY_PATH.with_suffix(".lock")
    _MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        data = _load()
        observations = data.setdefault("observations", [])
        identity = (record["run_id"], record["attempt"])
        existing = next((item for item in observations if isinstance(item, dict) and (item.get("run_id"), item.get("attempt")) == identity), None)
        if existing is None:
            observations.append(record)
        else:
            existing.update(record)
        data["observations"] = observations[-100:]
        temp = _MEMORY_PATH.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, _MEMORY_PATH)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return record
