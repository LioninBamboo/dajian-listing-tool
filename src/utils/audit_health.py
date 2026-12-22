"""Rules-only listing health and the "done" criterion for defect cleanup.

Agreed 2026-12-10: the cleanup is done when the full daily audit shows
CRITICAL == 0 and HIGH < 20 for 7 consecutive days, counting only the
deterministic (rule-based) checks. Issues from the LLM-backed FactSheet layer
(detail prefix ``[FactSheet]``) are reported separately and do not count:
the extracted fact list changes between runs, so the same listing can pass one
day and be flagged the next, and the count would never settle.

Agreed 2026-12-21: a day is judged after that day's scheduled auto-fixes.
Supplier-side changes (GIGA edits a color) are found and repaired the same day,
so they must not reset the streak. Only a fix whose live re-check succeeded
counts; the listing's issues are then replaced by whatever the re-check still
found. The counts at audit time stay in the history as ``rules``.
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


def effective_rules(entry: Mapping[str, Any]) -> Mapping[str, int]:
    """Counts a day is judged on: after verified auto-fixes when there were any."""
    return entry.get("rules_after_fix") or entry.get("rules") or {}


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
        if not day_is_healthy(effective_rules(history[day])):
            break
        streak += 1
        prev = date
    return streak


def _load_history(path: Path) -> dict[str, Any]:
    try:
        history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return {}
    return history if isinstance(history, dict) else {}


def _save_history(path: Path, history: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")


def record_full_audit(
    report: Mapping[str, Any],
    *,
    history_path: Path | str = DEFAULT_HISTORY_PATH,
    day: str | None = None,
    report_path: Path | str | None = None,
) -> dict[str, Any]:
    """Store today's rules/LLM counts (last full audit of the day wins).

    ``report_path`` ties the day to its report so that auto-fix runs started
    from it can be credited later.
    """
    rules, llm = split_severity_counts(report)
    path = Path(history_path)
    history = _load_history(path)
    day = day or str(report.get("generated_at") or datetime.now().isoformat())[:10]
    history[day] = {"rules": rules, "llm": llm, "total_published": report.get("total_published")}
    if report_path is not None:
        history[day]["report"] = Path(report_path).name
    _save_history(path, history)
    streak = healthy_streak(history)
    return {
        "rules": rules,
        "llm": llm,
        "healthy_today": day_is_healthy(rules),
        "streak_days": streak,
        "done": streak >= DONE_STREAK_DAYS,
    }


def record_autofix_outcome(
    fix_report: Mapping[str, Any],
    source_report_path: Path | str,
    *,
    history_path: Path | str = DEFAULT_HISTORY_PATH,
) -> dict[str, Any] | None:
    """Re-judge the audited day after a fix run started from its report.

    Returns None when ``source_report_path`` is not a recorded full audit.
    Several fix runs can credit the same audit; the latest re-check of a
    listing wins.
    """
    path = Path(history_path)
    history = _load_history(path)
    name = Path(source_report_path).name
    day = next((d for d in sorted(history, reverse=True) if history[d].get("report") == name), None)
    if day is None:
        return None
    entry = history[day]
    verified = dict(entry.get("auto_fixed") or {})
    for item in fix_report.get("issues") or []:
        residual = item.get("post_fix_issues")
        if residual is None or item.get("post_fix_verify_error"):
            continue  # not fixed, or the re-check could not confirm it
        verified[str(item.get("sku"))] = split_severity_counts({"issues": [{"issues": residual}]})[0]

    if verified:
        source = json.loads(Path(source_report_path).read_text(encoding="utf-8"))
        after = {s: 0 for s in _SEVERITIES}
        for item in source.get("issues") or []:
            counts = verified.get(str(item.get("sku")))
            if counts is None:
                counts = split_severity_counts({"issues": [item]})[0]
            for sev, n in counts.items():
                after[sev] = after.get(sev, 0) + n
        entry["auto_fixed"] = verified
        entry["rules_after_fix"] = after
        _save_history(path, history)

    rules = dict(effective_rules(entry))
    streak = healthy_streak(history)
    return {
        "day": day,
        "rules": rules,
        "rules_at_audit": entry.get("rules") or {},
        "auto_fixed_skus": sorted(verified),
        "after_auto_fix": True,
        "llm": entry.get("llm") or {},
        "healthy_today": day_is_healthy(rules),
        "streak_days": streak,
        "done": streak >= DONE_STREAK_DAYS,
    }


def summary_line(health: Mapping[str, Any]) -> str:
    rules, llm = health.get("rules") or {}, health.get("llm") or {}
    if health.get("after_auto_fix"):
        was = health.get("rules_at_audit") or {}
        label = (
            f"Rules-only after auto-fix ({len(health.get('auto_fixed_skus') or [])} verified; "
            f"at audit CRITICAL {was.get('CRITICAL', 0)}, HIGH {was.get('HIGH', 0)})"
        )
    else:
        label = "Rules-only" if health.get("healthy_today", True) else "Rules-only before auto-fix"
    status = "DONE" if health.get("done") else f"{health.get('streak_days', 0)}/{DONE_STREAK_DAYS} healthy days"
    return (
        f"{label}: CRITICAL {rules.get('CRITICAL', 0)}, HIGH {rules.get('HIGH', 0)} "
        f"(target 0 / <{DONE_MAX_HIGH_EXCLUSIVE}; {status}). "
        f"LLM FactSheet, not counted: CRITICAL {llm.get('CRITICAL', 0)}, HIGH {llm.get('HIGH', 0)}."
    )
