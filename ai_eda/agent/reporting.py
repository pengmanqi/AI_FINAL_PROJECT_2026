"""Shared human-readable reporting for test reports.

Both the sub-agent feedback layer and the persisted run payload use these
helpers so a report renders identically in the UI, history, and Patch Agent
feedback.
"""

from __future__ import annotations

from typing import Any

_STAGE_LABELS = {"compile": "Compile", "simulation": "Simulation"}


def compact_report(report: dict[str, Any] | None, artifact_ref: str | None = None, log_chars: int = 8000) -> dict[str, Any] | None:
    """Return a UI/persistence-safe report while retaining the full report as an artifact."""
    if report is None:
        return None
    compact = dict(report)
    for field in ("stdout", "stderr"):
        value = compact.get(field)
        if isinstance(value, str) and len(value) > log_chars:
            compact[field] = "[log excerpt; full report artifact: " + str(artifact_ref or "saved separately") + "]\n" + value[-log_chars:]
            compact[field + "_truncated"] = True
    if artifact_ref:
        compact["full_report_artifact"] = artifact_ref
    return compact


def stage_label(stage: str | None) -> str:
    return _STAGE_LABELS.get(stage or "", stage or "Unknown stage")


def report_summary(report: dict[str, Any] | None) -> str:
    if report is None:
        return "Verification has not run yet."
    if report.get("passed"):
        summary = f"Teacher TB passed ({stage_label(report.get('stage'))})."
        capability = report.get("cpu_capability") or {}
        level = capability.get("verified_level", capability.get("level"))
        if level is not None:
            summary += f" Verified CPU level: L{level}."
        return summary
    checks = report.get("checks") or []
    failed = ", ".join(item.get("name", "check") for item in checks[:4])
    suffix = f"; failed checks: {failed}" if failed else ""
    return f"Teacher TB failed ({stage_label(report.get('stage'))}){suffix}."
