import json

from src.utils.audit_health import (
    healthy_streak,
    record_full_audit,
    split_severity_counts,
    summary_line,
)


def _report(issues, day="2026-12-10T13:00:00"):
    return {"generated_at": day, "total_published": 10, "issues": [{"sku": "A", "issues": issues}]}


def test_factsheet_issues_are_counted_separately():
    rules, llm = split_severity_counts(_report([
        {"type": "source_aspect_mismatch", "severity": "CRITICAL", "detail": "Color: live Black vs source White"},
        {"type": "semantic_feature", "severity": "HIGH", "detail": "[FactSheet] wind resistant — source evidence: x"},
        {"type": "semantic_color", "severity": "CRITICAL", "detail": "[FactSheet] white — source evidence: NOT_FOUND"},
    ]))
    assert rules["CRITICAL"] == 1 and rules["HIGH"] == 0
    assert llm["CRITICAL"] == 1 and llm["HIGH"] == 1


def test_streak_needs_consecutive_healthy_days():
    ok = {"rules": {"CRITICAL": 0, "HIGH": 5}}
    bad = {"rules": {"CRITICAL": 1, "HIGH": 0}}
    hist = {f"2026-12-{d:02d}": ok for d in range(1, 8)}
    assert healthy_streak(hist) == 7
    hist["2026-12-04"] = bad
    assert healthy_streak(hist) == 3
    gap = {"2026-12-07": ok, "2026-12-05": ok}
    assert healthy_streak(gap) == 1
    assert healthy_streak({"2026-12-07": {"rules": {"CRITICAL": 0, "HIGH": 20}}}) == 0


def test_record_full_audit_persists_and_reports(tmp_path):
    path = tmp_path / "h.json"
    health = record_full_audit(_report([
        {"type": "semantic_feature", "severity": "HIGH", "detail": "[FactSheet] heavy-duty"},
    ]), history_path=path)
    assert health["healthy_today"] and health["streak_days"] == 1 and not health["done"]
    assert json.loads(path.read_text(encoding="utf-8"))["2026-12-10"]["llm"]["HIGH"] == 1
    assert "1/7" in summary_line(health)
