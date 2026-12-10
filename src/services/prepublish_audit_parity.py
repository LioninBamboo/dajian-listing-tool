"""Run the daily live audit's structured checks on a draft before publish.

Why: the pre-publish QC never ran the source-parameter / assembly / measurement
checks that ``audit_fix_active_listings.audit_single_product`` runs on live
listings every day.  A new listing whose generated Material, Color, Assembly
Required or dimensions differed from the supplier source therefore went live,
was flagged CRITICAL the next morning and was then "fixed" live by
source_aspect_autofix with a republish and a description rebuild — the main
inflow of new defects and of fixer regressions.

Here the same audit runs on the draft:

1. deterministic fixes the audit proposes for structured fields (aspect values,
   aspect removals, title cleanup) are applied to the draft;
2. the draft is audited again;
3. any CRITICAL/HIGH issue of a type the daily autofix would act on that is
   still present becomes a QC blocker, so the generator retries with that
   feedback or the draft stops before publish.

Semantic FactSheet claims are left to the existing QC (it filters supported
paraphrases); they are not re-blocked here.
"""

from __future__ import annotations

import copy
from typing import Any, Mapping

# Issue types the scheduled source_aspect_autofix acts on (or that it flags
# CRITICAL with a fix), i.e. what would otherwise be "repaired" live tomorrow.
PARITY_ISSUE_TYPES: frozenset[str] = frozenset(
    {
        "source_aspect_mismatch",
        "source_aspect_needs_review",
        "assembly_required_mismatch",
        "assembly_description_contradiction",
        "assembly_description_missing",
        "assembly_status_unsupported",
        "assembly_packaging_contradiction",
        "desc_dimension_mismatch",
        "desc_weight_mismatch",
        "description_raw_source_dump",
        "description_structure_missing_key_features",
        "missing_dimension",
        "wrong_dimension",
        "missing_weight",
        "wrong_weight",
        "incomplete_title",
        "title_cleanup",
        "store_brand_mismatch",
    }
)

_BLOCKING_SEVERITIES = {"CRITICAL", "HIGH"}


def _audit(sku: str, source: Mapping[str, Any], draft: Mapping[str, Any]):
    # Lazy import: the audit script is heavy and pulls in CLI-only modules.
    from scripts.audit_fix_active_listings import audit_single_product

    return audit_single_product(
        sku,
        source.get("title") or "",
        source.get("attributes") or {},
        source.get("specs") or {},
        dict(draft),
        source.get("description") or "",
        ebay_client=None,
        images_raw=source.get("images"),
        videos_raw=source.get("videos"),
        skip_fact_sheet=True,
    )


def apply_structured_fixes(draft: Mapping[str, Any], fixes: Mapping[str, Any]) -> tuple[dict, list[str]]:
    """Apply only deterministic field fixes; return (new_draft, notes)."""
    out = copy.deepcopy(dict(draft))
    aspects = dict(out.get("aspects") or {})
    notes: list[str] = []
    for key, value in (fixes or {}).items():
        key = str(key)
        if key == "__title__":
            if isinstance(value, str) and value.strip() and value != out.get("title"):
                out["title"] = value.strip()
                notes.append("title cleaned")
            continue
        if key.startswith("__remove__"):
            field = key[len("__remove__"):]
            if field in aspects:
                aspects.pop(field, None)
                notes.append(f"removed {field}")
            continue
        if key.startswith("__"):
            # Description rebuilds / live-only actions are not applied to a
            # draft; if their issue remains it becomes a blocker instead.
            continue
        new_values = value if isinstance(value, list) else [value]
        new_values = [str(v).strip() for v in new_values if str(v).strip()]
        if new_values and aspects.get(key) != new_values:
            notes.append(f"{key}: {aspects.get(key)} -> {new_values}")
            aspects[key] = new_values
    out["aspects"] = aspects
    return out, notes


def _blocking(issues) -> list[dict]:
    return [
        i
        for i in issues or []
        if isinstance(i, Mapping)
        and str(i.get("type") or "") in PARITY_ISSUE_TYPES
        and str(i.get("severity") or "").upper() in _BLOCKING_SEVERITIES
        and not i.get("report_only")
    ]


def enforce_audit_parity(
    sku: str,
    draft: Mapping[str, Any],
    *,
    source: Mapping[str, Any],
) -> dict[str, Any]:
    """Return {"draft", "applied", "blockers", "error"} for a generated draft.

    ``source`` carries title, description, attributes, specs, images, videos.
    An audit crash is reported as a blocker (fail closed): a draft the daily
    audit cannot read is not safe to publish either.
    """
    try:
        issues, fixes = _audit(sku, source, draft)
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "draft": dict(draft),
            "applied": [],
            "blockers": [f"[AuditParity] audit failed: {type(exc).__name__}: {exc}"],
            "error": str(exc),
        }

    new_draft, applied = apply_structured_fixes(draft, fixes)
    if applied:
        try:
            issues, _ = _audit(sku, source, new_draft)
        except Exception as exc:  # pragma: no cover - defensive
            return {
                "draft": new_draft,
                "applied": applied,
                "blockers": [f"[AuditParity] re-audit failed: {type(exc).__name__}: {exc}"],
                "error": str(exc),
            }

    blockers = [
        f"[AuditParity] {i.get('type')}: {str(i.get('detail') or '')[:240]}"
        for i in _blocking(issues)
    ]
    return {"draft": new_draft, "applied": applied, "blockers": blockers, "error": None}
