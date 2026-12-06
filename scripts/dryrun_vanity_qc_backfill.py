"""READ-ONLY dry run for the 2026-12-06 vanity QC blind spots.

Scans PUBLISHED / READY / PENDING rows in ebay_collection.db (opened read-only,
no eBay calls) and proposes fixes for:

  1. faucet cutout / faucet inclusion contradictions
  2. assembly contradictions (source says assembly required)
  3. wrong Item Depth (same logic as normalize_generated_listing)

Every proposal is re-checked with the same detectors; anything a proposal does
not clear is marked MANUAL. Nothing is written back.

Usage:
    python scripts/dryrun_vanity_qc_backfill.py [--out reports/vanity_qc_dryrun_20261206]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.utils.claim_diff_engine import (  # noqa: E402
    _check_assembly_contradictions,
    _strip_html_text,
    build_source_constraints,
    find_faucet_cutout_contradictions,
)
from src.utils.dimension_helpers import (  # noqa: E402
    extract_numeric_inches,
    resolve_expected_item_depth,
    validate_item_depth,
    validate_optional_item_depth_aspect,
)
from src.utils.listing_quality_gate import (  # noqa: E402
    _format_measurement,
    _seed_attributes_from_description,
    rewrite_assembly_copy,
)
from src.utils.publish_validation import first_aspect_text  # noqa: E402

STATUSES = ("PUBLISHED", "READY", "PENDING")


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _context(text: str, phrase: str, width: int = 70) -> str:
    plain = _strip_html_text(text or "")
    idx = plain.lower().find(phrase.lower())
    if idx < 0:
        return ""
    return "…" + plain[max(0, idx - width): idx + len(phrase) + width].replace("\n", " ") + "…"


def _after_context(before_text: str, after_text: str, phrase: str, width: int = 70) -> str:
    """Show the rewritten text at the spot where `phrase` used to be."""
    before_plain = _strip_html_text(before_text or "")
    after_plain = _strip_html_text(after_text or "")
    idx = before_plain.lower().find(phrase.lower())
    if idx < 0:
        return ""
    anchor = before_plain[max(0, idx - 40): idx]
    pos = after_plain.find(anchor) if anchor else -1
    if pos < 0:
        return "(context changed; review full description)"
    start = pos + len(anchor)
    return "…" + after_plain[max(0, start - width): start + len(phrase) + width + 40].replace("\n", " ") + "…"


def _faucet_replacement(phrase: str, source_lower: str) -> str | None:
    p = phrase.lower()
    has_holes = bool(re.search(r"centerset|center-?set|pre-?drilled|faucet\s+(?:mount|holes?)|faucet\s+will\s+fit", source_lower))
    if "installation" in p:
        return "faucet installation required"
    if "cutout" in p or "faucet" in p:
        return "pre-drilled faucet holes (faucet sold separately)" if has_holes else "faucet sold separately"
    return None


def _claims(title, desc, aspects, constraints):
    return [
        *find_faucet_cutout_contradictions(constraints, title, desc, aspects),
        *_check_assembly_contradictions(constraints, title, desc, aspects),
    ]


def scan_claims(row) -> list[dict]:
    sku, status, listing_id, s_title, s_desc, attrs, specs, opt = row
    title = str(opt.get("title") or "")
    desc = str(opt.get("description") or "")
    aspects = _dict(opt.get("aspects"))
    constraints = build_source_constraints(attrs=attrs, specs=specs, source_description=s_desc, source_title=s_title)
    violations = _claims(title, desc, aspects, constraints)
    if not violations:
        return []

    # Build the proposal.
    new_title, new_desc, new_aspects = title, desc, dict(aspects)
    source_lower = str(constraints.get("source_text") or "").lower()
    for v in violations:
        if v.claim_type == "faucet_cutout_contradiction":
            repl = _faucet_replacement(v.claim_text, source_lower)
            if repl:
                pat = re.escape(v.claim_text).replace(r"\ ", r"\s+")
                new_desc = re.sub(pat, repl, new_desc, flags=re.IGNORECASE)
                new_title = re.sub(pat, repl, new_title, flags=re.IGNORECASE)
        elif v.claim_type == "assembly_contradiction":
            if v.location == "aspects.Assembly Required":
                new_aspects["Assembly Required"] = ["Yes"]
    if any(v.claim_type == "assembly_contradiction" for v in violations):
        new_desc = rewrite_assembly_copy(new_desc, "Yes")

    remaining = _claims(new_title, new_desc, new_aspects, constraints)
    remaining_keys = {(r.claim_type, r.claim_text.lower(), r.location) for r in remaining}

    out = []
    for v in violations:
        field_text = title if v.location == "title" else desc
        after_text = new_title if v.location == "title" else new_desc
        unresolved = (v.claim_type, v.claim_text.lower(), v.location) in remaining_keys
        out.append(
            {
                "sku": sku,
                "status": status,
                "listing_id": listing_id or "",
                "claim_type": v.claim_type,
                "severity": v.severity,
                "location": v.location,
                "phrase": v.claim_text,
                "before": _context(field_text, v.claim_text) if v.location in ("title", "description") else v.claim_text,
                "after": (
                    "Assembly Required: Yes"
                    if v.location == "aspects.Assembly Required"
                    else _after_context(field_text, after_text, v.claim_text)
                ),
                "action": "MANUAL" if unresolved else "AUTO",
                "source_evidence": v.source_evidence,
            }
        )
    for r in remaining:
        if (r.claim_type, r.claim_text.lower(), r.location) not in {(v.claim_type, v.claim_text.lower(), v.location) for v in violations}:
            out.append(
                {
                    "sku": sku, "status": status, "listing_id": listing_id or "",
                    "claim_type": r.claim_type, "severity": r.severity, "location": r.location,
                    "phrase": r.claim_text, "before": "", "after": _context(new_desc, r.claim_text),
                    "action": "MANUAL (introduced by rewrite)", "source_evidence": r.source_evidence,
                }
            )
    return out


def scan_depth(row) -> dict | None:
    sku, status, listing_id, s_title, s_desc, attrs, specs, opt = row
    aspects = _dict(opt.get("aspects"))
    if "Item Depth" not in aspects:
        return None
    kwargs = dict(attributes=attrs, specs=specs, source_title=s_title, source_description=s_desc)
    check = validate_optional_item_depth_aspect(aspects, **kwargs)
    if not check:
        return None

    old = first_aspect_text(aspects, "Item Depth")
    seeded = _seed_attributes_from_description(attrs, str(opt.get("description") or ""))
    expected = resolve_expected_item_depth(attrs=seeded, specs=specs, source_title=s_title, source_description=s_desc)
    basis = ""
    new = None
    if expected is not None:
        new, basis = _format_measurement(expected, "in"), "source depth/width"
    else:
        live_depth = extract_numeric_inches(old)
        live_length = extract_numeric_inches(first_aspect_text(aspects, "Item Length"))
        live_width = extract_numeric_inches(first_aspect_text(aspects, "Item Width"))
        if live_depth is not None and validate_item_depth(live_depth, live_length=live_length, live_width=live_width):
            if live_width and live_width > 0:
                new, basis = _format_measurement(live_width, "in"), "listing Item Width"
            else:
                basis = "drop aspect"

    proposed = dict(aspects)
    if new:
        proposed["Item Depth"] = [new]
    else:
        proposed.pop("Item Depth", None)
    still_bad = validate_optional_item_depth_aspect(proposed, **kwargs)

    new_n = extract_numeric_inches(new) if new else None
    listing_lw = [
        x for x in (
            extract_numeric_inches(first_aspect_text(aspects, "Item Length")),
            extract_numeric_inches(first_aspect_text(aspects, "Item Width")),
        ) if x
    ]
    dims_disagree = bool(new_n and listing_lw and all(abs(new_n - x) > 1.0 for x in listing_lw))

    old_n = extract_numeric_inches(old)
    len_n = extract_numeric_inches(first_aspect_text(aspects, "Item Length"))
    pattern = "depth==length" if old_n is not None and len_n is not None and abs(old_n - len_n) < 0.06 else "other"
    return {
        "sku": sku,
        "status": status,
        "listing_id": listing_id or "",
        "item_length": first_aspect_text(aspects, "Item Length"),
        "item_width": first_aspect_text(aspects, "Item Width"),
        "item_height": first_aspect_text(aspects, "Item Height"),
        "old_depth": old,
        "new_depth": new or ("(remove)" if basis == "drop aspect" else ""),
        "basis": basis or "none",
        "pattern": pattern,
        "action": "MANUAL" if (still_bad or not basis or dims_disagree) else "AUTO",
        "note": "listing Length/Width disagree with source depth; verify source dims" if dims_disagree else "",
        "error": check[0],
        "residual_error": still_bad[0] if still_bad else "",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "ebay_collection.db"))
    ap.add_argument("--out", default=str(ROOT / "reports" / "vanity_qc_dryrun_20261206"))
    args = ap.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(f"file:{Path(args.db).as_posix()}?mode=ro", uri=True)
    placeholders = ",".join("?" * len(STATUSES))
    rows = conn.execute(
        f"select sku,status,listing_id,title,description,attributes,specs,optimization "
        f"from collected_products where status in ({placeholders})",
        STATUSES,
    ).fetchall()

    claim_rows, depth_rows = [], []
    for sku, status, listing_id, title, desc, attrs, specs, opt in rows:
        rec = (sku, status, listing_id, title or "", desc or "", _dict(_json(attrs)), _dict(_json(specs)), _dict(_json(opt)))
        claim_rows.extend(scan_claims(rec))
        d = scan_depth(rec)
        if d:
            depth_rows.append(d)

    order = {s: i for i, s in enumerate(STATUSES)}
    claim_rows.sort(key=lambda r: (order[r["status"]], r["claim_type"], r["sku"]))
    depth_rows.sort(key=lambda r: (order[r["status"]], r["action"] != "MANUAL", r["sku"]))

    for name, data in (("claims.csv", claim_rows), ("depth.csv", depth_rows)):
        with open(out_dir / name, "w", newline="", encoding="utf-8-sig") as fh:
            if data:
                w = csv.DictWriter(fh, fieldnames=list(data[0].keys()))
                w.writeheader()
                w.writerows(data)

    summary = {
        "scanned": len(rows),
        "claims_by_type_status": Counter(f"{r['claim_type']}|{r['status']}|{r['action']}" for r in claim_rows),
        "claim_skus": len({r["sku"] for r in claim_rows}),
        "depth_by_status_action": Counter(f"{r['status']}|{r['action']}" for r in depth_rows),
        "depth_by_basis": Counter(r["basis"] for r in depth_rows),
        "depth_by_pattern": Counter(r["pattern"] for r in depth_rows),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    print(f"written: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
