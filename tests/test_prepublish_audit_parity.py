import pytest

pytestmark = pytest.mark.audit_parity

import src.services.prepublish_audit_parity as parity_mod
from src.services.prepublish_audit_parity import apply_structured_fixes, enforce_audit_parity

SOURCE = {"title": "Src", "description": "", "attributes": {"Main Material": "Solid Wood"}, "specs": {}}


def _fake_audit(sequence):
    calls = []

    def fake(sku, source, draft):
        calls.append(draft)
        return sequence[min(len(calls) - 1, len(sequence) - 1)](draft)

    return fake, calls


def test_structured_fixes_applied_and_reaudited(monkeypatch):
    def first(draft):
        return (
            [{"type": "source_aspect_mismatch", "severity": "CRITICAL", "detail": "Material"}],
            {
                "Material": ["Solid Wood"],
                "__remove__Assembly Status": True,
                "__source_parameter_rebuild__": True,
                "__title__": "Clean Title",
            },
        )

    def second(draft):
        assert draft["aspects"]["Material"] == ["Solid Wood"]
        return ([], {})

    fake, calls = _fake_audit([first, second])
    monkeypatch.setattr(parity_mod, "_audit", fake)
    draft = {"title": "Dirty Title", "description": "<p>x</p>", "aspects": {"Material": ["Wood"], "Assembly Status": ["Unassembled"]}}
    res = enforce_audit_parity("SKU", draft, source=SOURCE)
    assert res["blockers"] == []
    assert res["draft"]["aspects"] == {"Material": ["Solid Wood"]}
    assert res["draft"]["title"] == "Clean Title"
    assert res["draft"]["description"] == "<p>x</p>"  # never rebuilt on a draft
    assert len(calls) == 2
    assert draft["aspects"]["Material"] == ["Wood"]  # input not mutated


def test_remaining_parity_issue_blocks(monkeypatch):
    def audit(draft):
        return (
            [
                {"type": "assembly_description_contradiction", "severity": "CRITICAL", "detail": "desc says no assembly"},
                {"type": "semantic_feature", "severity": "HIGH", "detail": "[FactSheet] heavy duty"},
                {"type": "non_applicable_aspect", "severity": "MEDIUM", "detail": "x"},
                {"type": "source_aspect_mismatch", "severity": "LOW", "detail": "y"},
            ],
            {"__assembly_desc_update__": "Yes"},
        )

    fake, calls = _fake_audit([audit])
    monkeypatch.setattr(parity_mod, "_audit", fake)
    res = enforce_audit_parity("SKU", {"aspects": {}}, source=SOURCE)
    assert len(res["blockers"]) == 1
    assert "assembly_description_contradiction" in res["blockers"][0]
    assert len(calls) == 1  # nothing applied -> no re-audit


def test_audit_crash_fails_closed(monkeypatch):
    def boom(sku, source, draft):
        raise RuntimeError("taxonomy down")

    monkeypatch.setattr(parity_mod, "_audit", boom)
    res = enforce_audit_parity("SKU", {"aspects": {}}, source=SOURCE)
    assert res["blockers"] and "audit failed" in res["blockers"][0]


def test_apply_structured_fixes_skips_noop():
    out, notes = apply_structured_fixes({"aspects": {"Color": ["Black"]}}, {"Color": "Black"})
    assert notes == [] and out["aspects"]["Color"] == ["Black"]


def test_parity_audit_skips_llm_fact_sheet(monkeypatch):
    import scripts.audit_fix_active_listings as audit_mod
    from src.utils import listing_fact_sheet as lfs

    def no_llm(**kwargs):
        raise AssertionError("FactSheet LLM must not run in pre-publish parity")

    monkeypatch.setattr(lfs, "check_fact_sheet_violations", no_llm)
    seen = {}
    real = audit_mod.audit_single_product

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(audit_mod, "audit_single_product", spy)
    draft = {
        "title": "Solid Wood Side Table",
        "description": "<h3>KEY FEATURES</h3><ul><li>Solid wood top</li></ul>",
        "categoryId": "38205",
        "aspects": {"Material": ["Solid Wood"]},
    }
    res = parity_mod.enforce_audit_parity("SKU-NOLLM", draft, source=SOURCE)
    assert seen.get("skip_fact_sheet") is True
    assert res["error"] is None
