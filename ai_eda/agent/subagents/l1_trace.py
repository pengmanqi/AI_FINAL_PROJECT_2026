"""Extract a bounded first-fetch trace from the current Tester VCD."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_IMPORT_RE = re.compile(r"^\$scope\s+\S+\s+(\S+)\s+\$end")
_UP_RE = re.compile(r"^\$upscope\s+\$end")
_VAR_RE = re.compile(r"^\$var\s+\S+\s+\d+\s+(\S+)\s+(\S+)")
_SCALAR_RE = re.compile(r"^([01xXzZ])(\S+)$")
_VECTOR_RE = re.compile(r"^[bB]([01xXzZ]+)\s+(\S+)$")

_TRACK = (
    "clk", "rst_n", "imem_valid", "imem_ready", "imem_addr",
    "ic_mem_req_valid", "ic_mem_req_addr", "ic_mem_req_ready", "ic_mem_resp_valid",
    "if_icache_req_valid", "if_icache_req_addr", "if_icache_req_ready",
    "if_icache_resp_valid", "if_stall", "if_id_valid", "cur_pc", "halt_pending",
    "ic_cpu_req_valid", "ic_cpu_req_ready", "ic_cpu_resp_valid", "ic_state",
    "ic_refill_word", "ic_refill_req_pending", "if_req_pending",
    "if_resp_to_ifid", "if_resp_to_skid", "if_skid_valid",
    "ic_mem_req_valid_inner", "ic_mem_req_addr_inner", "ic_mem_resp_valid_inner",
    "ic_refill_idx", "ic_req_addr", "ic_req_wsel", "ic_refill_base_addr",
)
_BASE_NAME = {
    "ic_cpu_req_valid": "cpu_req_valid",
    "ic_cpu_req_ready": "cpu_req_ready",
    "ic_cpu_resp_valid": "cpu_resp_valid",
    "ic_state": "state",
    "ic_refill_word": "refill_word",
    "ic_refill_req_pending": "refill_req_pending",
    "if_req_pending": "req_pending",
    "if_resp_to_ifid": "resp_to_ifid",
    "if_resp_to_skid": "resp_to_skid",
    "if_skid_valid": "skid_valid",
    "ic_mem_req_valid_inner": "mem_req_valid",
    "ic_mem_req_addr_inner": "mem_req_addr",
    "ic_mem_resp_valid_inner": "mem_resp_valid",
    "ic_refill_idx": "refill_idx",
    "ic_req_addr": "req_addr",
    "ic_req_wsel": "req_wsel",
    "ic_refill_base_addr": "refill_base_addr",
}


def _format(value: str) -> str:
    value = value.lower()
    if any(ch in value for ch in "xz"):
        return value
    try:
        number = int(value, 2)
        return f"0x{number:x}" if len(value) > 1 else str(number)
    except ValueError:
        return value


def extract_l1_fetch_trace(path: str | Path, *, max_cycles: int = 32) -> dict[str, Any]:
    """Capture only first-reset-release fetch signals; never stores source code or raw VCD."""
    path = Path(path)
    try:
        lines = path.open("r", encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"status": "unavailable", "reason": type(exc).__name__, "samples": []}

    scopes: list[str] = []
    vars_by_path: dict[str, str] = {}
    aliases: dict[str, list[str]] = {name: [] for name in _TRACK}
    try:
        with lines:
            body = []
            in_header = True
            for raw in lines:
                line = raw.strip()
                if in_header:
                    if match := _IMPORT_RE.match(line):
                        scopes.append(match.group(1))
                    elif _UP_RE.match(line):
                        if scopes:
                            scopes.pop()
                    elif line.startswith("$var "):
                        match = _VAR_RE.match(line)
                        if match:
                            identifier, name = match.groups()
                            full = ".".join(scopes + [name])
                            vars_by_path[full] = identifier
                            for alias, basename in _BASE_NAME.items():
                                if name == basename:
                                    aliases[alias].append(full)
                            if name in aliases:
                                aliases[name].append(full)
                    elif line == "$enddefinitions $end":
                        in_header = False
                else:
                    body.append(line)
    except OSError as exc:
        return {"status": "unavailable", "reason": type(exc).__name__, "samples": []}

    def rank(full: str, name: str) -> tuple[int, int]:
        score = 0
        if ".dut." in f".{full}.":
            score += 10
        if full.endswith(".dut." + name):
            score += 20
        if name == "clk" and full.endswith(".dut.clk"):
            score += 20
        if name.startswith("ic_") and ".u_icache." in full:
            score += 40
        if name.startswith("if_") and ".u_if." in full:
            score += 40
        return score, -len(full)

    selected: dict[str, str] = {}
    for name, paths in aliases.items():
        if paths:
            selected[name] = vars_by_path[max(paths, key=lambda item: rank(item, name))]

    missing = [name for name in ("clk", "rst_n", "imem_valid", "imem_addr") if name not in selected]
    if missing:
        return {
            "status": "unavailable",
            "reason": "VCD is missing required top-level fetch signals",
            "missing": missing,
            "available": sorted(name for name, paths in aliases.items() if paths),
            "samples": [],
        }

    by_id = {identifier: name for name, identifier in selected.items()}
    values: dict[str, str] = {}
    samples: list[dict[str, Any]] = []
    timestamp = 0
    clk_prev = ""
    reset_seen = False
    cycle = 0
    last_sample: dict[str, str] = {}

    def sample() -> None:
        nonlocal reset_seen, cycle, last_sample
        rst = values.get(selected["rst_n"], "")
        if rst == "1":
            reset_seen = True
        if not reset_seen or values.get(selected["clk"], "") != "1":
            return
        cycle += 1
        current = {name: _format(values.get(identifier, "x")) for name, identifier in selected.items() if name != "clk"}
        if cycle <= 3 or cycle % 8 == 0 or current != last_sample:
            samples.append({"cycle_after_reset_release": cycle, **current})
            last_sample = current
        if cycle >= max_cycles:
            return

    for line in body:
        if line.startswith("#"):
            if timestamp and values.get(selected["clk"], "") != clk_prev and values.get(selected["clk"], "") == "1":
                sample()
                if cycle >= max_cycles:
                    break
            timestamp = 1
            clk_prev = values.get(selected["clk"], "")
            continue
        match = _SCALAR_RE.match(line)
        if match:
            value, identifier = match.groups()
            if identifier in by_id:
                values[identifier] = value.lower()
            continue
        match = _VECTOR_RE.match(line)
        if match:
            value, identifier = match.groups()
            if identifier in by_id:
                values[identifier] = value.lower()

    return {
        "status": "captured" if samples else "no_post_reset_samples",
        "source": "current Tester activity.vcd; first reset release only",
        "signals": list(selected),
        "samples": samples[:max_cycles],
        "note": "A waveform trace is observation evidence, not proof of the RTL's internal intent.",
    }
