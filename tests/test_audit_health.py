import json

from src.utils.audit_health import (
    healthy_streak,
    record_autofix_outcome,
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


_COLOR = {"type": "source_aspect_mismatch", "severity": "CRITICAL", "detail": "[SourceParameter] Color"}
_VIDEO = {"type": "missing_video", "severity": "HIGH", "detail": "no videoIds"}
_LLM = {"type": "semantic_color", "severity": "CRITICAL", "detail": "[FactSheet] white"}


def _audited(tmp_path):
    source = {
        "generated_at": "2026-12-21T13:48:00",
        "issues": [
            {"sku": "A", "issues": [_COLOR]},
            {"sku": "B", "issues": [_COLOR, _LLM]},
            {"sku": "C", "issues": [_VIDEO]},
        ],
    }
    src = tmp_path / "listing_audit_fix_20261221_125641.json"
    src.write_text(json.dumps(source), encoding="utf-8")
    hist = tmp_path / "h.json"
    health = record_full_audit(source, history_path=hist, report_path=src)
    assert not health["healthy_today"]
    assert "before auto-fix" in summary_line(health)
    return src, hist


def test_day_becomes_healthy_after_verified_autofixes(tmp_path):
    src, hist = _audited(tmp_path)
    first = record_autofix_outcome(
        {"issues": [{"sku": "A", "post_fix_issues": []}]}, src, history_path=hist)
    assert first["rules"]["CRITICAL"] == 1 and first["streak_days"] == 0

    # A second run from the same audit (video job) keeps the first run's credit.
    second = record_autofix_outcome(
        {"issues": [{"sku": "B", "post_fix_issues": [_LLM]}, {"sku": "C", "post_fix_issues": []}]},
        src, history_path=hist)
    assert second["rules"]["CRITICAL"] == 0 and second["rules"]["HIGH"] == 0
    assert second["healthy_today"] and second["streak_days"] == 1
    assert "3 verified; at audit CRITICAL 2, HIGH 1" in summary_line(second)
    saved = json.loads(hist.read_text(encoding="utf-8"))["2026-12-21"]
    assert saved["rules"]["CRITICAL"] == 2  # audit-time counts are kept


def test_unverified_or_residual_fixes_still_count(tmp_path):
    src, hist = _audited(tmp_path)
    out = record_autofix_outcome({"issues": [
        {"sku": "A", "issues": [_COLOR], "fixes_applied": ["ERROR: PUT failed"]},
        {"sku": "B", "post_fix_issues": [], "post_fix_verify_error": "unreadable"},
        {"sku": "C", "post_fix_issues": [_COLOR]},  # the fix broke something else
    ]}, src, history_path=hist)
    assert out["rules"]["CRITICAL"] == 3 and out["rules"]["HIGH"] == 0
    assert out["auto_fixed_skus"] == ["C"] and not out["healthy_today"]


def test_fix_run_from_an_unrecorded_report_changes_nothing(tmp_path):
    src, hist = _audited(tmp_path)
    before = hist.read_text(encoding="utf-8")
    assert record_autofix_outcome({"issues": []}, tmp_path / "other.json", history_path=hist) is None
    assert hist.read_text(encoding="utf-8") == before


def test_new_full_audit_same_day_drops_earlier_fix_credit(tmp_path):
    src, hist = _audited(tmp_path)
    record_autofix_outcome({"issues": [{"sku": "A", "post_fix_issues": []}]}, src, history_path=hist)
    record_full_audit(json.loads(src.read_text(encoding="utf-8")), history_path=hist, report_path="later.json")
    assert "rules_after_fix" not in json.loads(hist.read_text(encoding="utf-8"))["2026-12-21"]
