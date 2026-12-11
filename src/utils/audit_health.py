"""Rules-only listing health and the "done" criterion for defect cleanup.

Agreed 2026-12-10: the cleanup is done when the full daily audit shows
CRITICAL == 0 and HIGH < 20 for 7 consecutive days, counting only the
deterministic (rule-based) checks. Issues from the LLM-backed FactSheet layer
(detail prefix ``[FactSheet]``) are reported separately and do not count:
the extracted fact list changes between runs, so the same listing can pass one
day and be flagged the next, and the count would never settle.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

DONE_MAX_CRITICAL = 0
DONE_MAX_HIGH_EXCLUSIVE = 20
DONE_STREAK_DAYS = 7
DEFAULT_HISTORY_PATH = Path("logs") / "audit_health_history.json"

_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")


def is_llm_issue(issue: Mapping[str, Any]) -> bool:
    return str(issue.get("detail") or "").lstrip().startswith("[FactSheet]")


def split_severity_counts(report: Mapping[str, Any]) -> tuple[dict[str, int], dict[str, int]]:
    """(rules_counts, llm_counts) over every content issue in an audit report."""
    rules = {s: 0 for s in _SEVERITIES}
    llm = {s: 0 for s in _SEVERITIES}
    for item in report.get("issues") or []:
        for issue in item.get("issues") or []:
            sev = str(issue.get("severity") or "MEDIUM").upper()
            bucket = llm if is_llm_issue(issue) else rules
            bucket[sev] = bucket.get(sev, 0) + 1
    return rules, llm


def day_is_healthy(rules_counts: Mapping[str, int]) -> bool:
    return (
        int(rules_counts.get("CRITICAL", 0)) <= DONE_MAX_CRITICAL
        and int(rules_counts.get("HIGH", 0)) < DONE_MAX_HIGH_EXCLUSIVE
    )


def healthy_streak(history: Mapping[str, Mapping[str, Any]]) -> int:
    """Consecutive most-recent recorded days that meet the criterion.

    A missing calendar day breaks the streak: no audit means no evidence.
    """
    streak = 0
    prev = None
    for day in sorted(history, reverse=True):
        date = datetime.strptime(day, "%Y-%m-%d").date()
        if prev is not None and (prev - date).days != 1:
            break
        if not day_is_healthy(history[day].get("rules") or {}):
            break
        streak += 1
        prev = date
    return streak


def record_full_audit(
    report: Mapping[str, Any],
    *,
    history_path: Path | str = DEFAULT_HISTORY_PATH,
    day: str | None = None,
) -> dict[str, Any]:
    """Store today's rules/LLM counts (last full audit of the day wins)."""
    rules, llm = split_severity_counts(report)
    path = Path(history_path)
    try:
        history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        history = {}
    day = day or str(report.get("generated_at") or datetime.now().isoformat())[:10]
    history[day] = {"rules": rules, "llm": llm, "total_published": report.get("total_published")}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    streak = healthy_streak(history)
    return {
        "rules": rules,
        "llm": llm,
        "healthy_today": day_is_healthy(rules),
        "streak_days": streak,
        "done": streak >= DONE_STREAK_DAYS,
    }


def summary_line(health: Mapping[str, Any]) -> str:
    rules, llm = health.get("rules") or {}, health.get("llm") or {}
    status = "DONE" if health.get("done") else f"{health.get('streak_days', 0)}/{DONE_STREAK_DAYS} healthy days"
    return (
        f"Rules-only: CRITICAL {rules.get('CRITICAL', 0)}, HIGH {rules.get('HIGH', 0)} "
        f"(target 0 / <{DONE_MAX_HIGH_EXCLUSIVE}; {status}). "
        f"LLM FactSheet, not counted: CRITICAL {llm.get('CRITICAL', 0)}, HIGH {llm.get('HIGH', 0)}."
    )
