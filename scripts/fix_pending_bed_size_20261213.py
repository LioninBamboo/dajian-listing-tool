"""Fix the two PENDING bunk-bed drafts whose bed size was narrowed
(`bed_size_mismatch` BLOCKERs, 2026-12-13).  DB only: neither draft is live.

- W5305S00003: source "Twin XL over Twin XL Bunk Bed with an Attached Full
  Loft Bed"; draft said "Twin over Twin XL" and Compatible Mattress Size Twin.
- W1580S00229: source "Full XL over Full XL Metal Bunk Bed"; draft said
  "Full Over Full" and Compatible Mattress Size Full.

Titles are rewritten from source wording to <= 80 characters (the publisher
cuts at 80, which would have left "...Twin over Twin X").  The size phrase in
the description is corrected the same way.  Default dry-run; --apply writes,
after backing up the optimization JSON.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "ebay_collection.db"
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"pending_bed_size_{datetime.now():%Y%m%d_%H%M%S}"

FIXES = {
    "W5305S00003": {
        "title": "L-Shaped Triple Bunk Bed Twin XL over Twin XL with Full Loft, Desk and Wardrobe",
        "sizes": ["Twin XL", "Full"],
        "desc_replace": [("Twin over Twin XL", "Twin XL over Twin XL")],
    },
    "W1580S00229": {
        "title": "Full XL over Full XL Metal Bunk Bed, Separable, with Guardrail, Walnut",
        "sizes": ["Full XL"],
        "desc_replace": [("Full Over Full", "Full XL Over Full XL"), ("Full over Full", "Full XL over Full XL")],
    },
}


def main() -> int:
    from src.utils.listing_quality_gate import validate_listing_quality
    from src.utils.source_spec_consistency import find_source_spec_consistency_issues

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    conn = sqlite3.connect(str(DB_PATH))
    rc = 0
    for sku, fix in FIXES.items():
        row = conn.execute(
            "SELECT status, title, description, attributes, specs, optimization, logs FROM collected_products WHERE sku=?",
            (sku,),
        ).fetchone()
        status, src_title, src_desc, attrs_json, specs_json, opt_json, logs_json = row
        if status != "PENDING":
            print(f"SKIP {sku}: status {status}, expected PENDING")
            rc = 1
            continue
        opt = json.loads(opt_json or "{}")
        attrs = json.loads(attrs_json or "{}")
        specs = json.loads(specs_json or "{}")
        new = dict(opt)
        assert len(fix["title"]) <= 80, (sku, len(fix["title"]))
        new["title"] = fix["title"]
        new["aspects"] = {**(opt.get("aspects") or {}), "Compatible Mattress Size": list(fix["sizes"])}
        desc = str(opt.get("description") or "")
        for old, repl in fix["desc_replace"]:
            desc = desc.replace(old, repl)
        new["description"] = desc

        before_codes = {i.code for i in find_source_spec_consistency_issues(
            description=str(opt.get("description") or ""), aspects=opt.get("aspects"), source_title=src_title,
            source_description=src_desc, attributes=attrs)}
        after_codes = {i.code for i in find_source_spec_consistency_issues(
            description=desc, aspects=new["aspects"], source_title=src_title,
            source_description=src_desc, attributes=attrs)}
        gate_before = {i.code for i in validate_listing_quality(
            opt, source_title=src_title, source_description=src_desc, attributes=attrs, specs=specs) if i.severity == "BLOCKER"}
        gate_after = {i.code for i in validate_listing_quality(
            new, source_title=src_title, source_description=src_desc, attributes=attrs, specs=specs) if i.severity == "BLOCKER"}
        print(f"{sku}: title {len(opt.get('title', ''))}->{len(new['title'])} chars | "
              f"CMS {opt.get('aspects', {}).get('Compatible Mattress Size')} -> {new['aspects']['Compatible Mattress Size']}")
        print(f"   rule codes {sorted(before_codes)} -> {sorted(after_codes)}")
        print(f"   gate blockers {sorted(gate_before)} -> {sorted(gate_after)}")
        if "bed_size_mismatch" in after_codes or (gate_after - gate_before):
            print(f"   BLOCKED: fix leaves or adds blockers")
            rc = 1
            continue
        if not args.apply:
            continue
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        (BACKUP_DIR / f"{sku}.db.json").write_text(opt_json or "", encoding="utf-8")
        logs = json.loads(logs_json or "[]")
        if not isinstance(logs, list):
            logs = []
        logs.append({"event": "pending_bed_size_fix", "sku": sku, "title_before": opt.get("title"),
                     "cms_before": opt.get("aspects", {}).get("Compatible Mattress Size"),
                     "at": datetime.now().isoformat()})
        conn.execute(
            "UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
            (json.dumps(new, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku),
        )
        conn.commit()
        print(f"   WRITTEN (backup {BACKUP_DIR})")
    conn.close()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
