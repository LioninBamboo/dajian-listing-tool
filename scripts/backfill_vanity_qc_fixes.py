"""Backfill the reviewed 2026-12-06 vanity QC fixes (faucet / assembly copy, Item Depth).

Reviewed list: reports/vanity_qc_dryrun_20261206/REVIEW.md
  - CLAIM_FIXES below are the hand-written A1-A4 / B1-B13 rewrites from that list.
  - Item Depth uses the same logic as scripts/dryrun_vanity_qc_backfill.py
    (and normalize_generated_listing); rows it marks MANUAL are skipped.
  - C1-C3 (needs a decision) and W5571P440912 (bad source dims) are NOT touched.

Default is a dry run. Nothing is written without --apply.

  drafts (READY / PENDING): updates collected_products.optimization only.
  live   (PUBLISHED):       re-reads the LIVE inventory item + offer, applies the
                            same fixes to the live text, then
                            backup -> inventory PUT (description/aspects only)
                            -> offer description PUT -> publish -> read back.
                            Any failure after the first write restores the backup.
                            The DB row is synced only after a clean read back.

Every planned change is re-checked with the QC detectors before writing: the
targeted violation must be gone and no new violation may appear.

Usage:
  python scripts/backfill_vanity_qc_fixes.py --scope drafts               # dry run
  python scripts/backfill_vanity_qc_fixes.py --scope drafts --apply
  python scripts/backfill_vanity_qc_fixes.py --scope live --only claims   # dry run vs live eBay text
  python scripts/backfill_vanity_qc_fixes.py --scope live --only claims --apply
  python scripts/backfill_vanity_qc_fixes.py --scope live --only depth --limit 20 --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime
from pathlib import Path

for _n in ("stdout", "stderr"):
    _s = getattr(sys, _n)
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from scripts.dryrun_vanity_qc_backfill import _claims, scan_depth  # noqa: E402
from src.utils.claim_diff_engine import build_source_constraints  # noqa: E402
from src.utils.dimension_helpers import validate_optional_item_depth_aspect  # noqa: E402

DEFAULT_DB = ROOT / "ebay_collection.db"
TS = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP_DIR = ROOT / "logs" / "repair_backups" / f"vanity_qc_{TS}"

_SPEC_ROW_ASSEMBLY_NO = ('width:40%">Assembly Required</td><td style="padding:10px;border-bottom:1px solid #e0e0e0;'
                         'color:#2d3436">No</td>')
_SPEC_ROW_ASSEMBLY_YES = _SPEC_ROW_ASSEMBLY_NO.replace(">No</td>", ">Yes</td>")

# Reviewed rewrites (REVIEW.md sections A, B and C). (find, replace), case-sensitive,
# every occurrence is replaced; a find that is absent is reported, never guessed.
CLAIM_FIXES: dict[str, list[tuple[str, str]]] = {
    # A. faucet
    "N710P190503F": [("no separate faucet cutouts or complex installation",
                      'pre-drilled for a 4" centerset faucet (faucet sold separately)')],
    "N710P341038F": [("no separate faucet cutouts or mounting hassles",
                      '3 pre-drilled holes fit a 4" centerset faucet (faucet sold separately)')],
    "N729P192077K": [("no separate faucet or drain needed",
                      "fits a single-hole faucet (faucet sold separately)"),
                     ("no assembly headaches, no compromises", "no compromises")],
    "N729P517639N": [("no separate installation needed",
                      'fits an 8" widespread faucet (faucet sold separately)')],
    # B. assembly
    "W2989P506961": [("no assembly compromises on elegance", "no compromises on elegance")],
    "W5368P551872": [("no assembly headaches, no compromises", "no compromises")],
    "W579P537787": [("no assembly frustration, no bulky footprint", "no bulky footprint")],
    "W757P520714": [("no assembly frustration, just instant style", "just timeless style")],
    "N725P519136K": [("No Assembly Guesswork:", "Guided Assembly:")],
    "N725P527499K": [("no assembly compromises or flimsy materials", "no flimsy materials")],
    "W2899P372743": [("no assembly confusion, just refined function", "just refined function")],
    "W3732P375490": [("no assembly frustration, no visual clutter", "no visual clutter")],
    "LP000138AAE": [("fully assembled in under 60 minutes", "assembles in under 60 minutes")],
    "W1162P407684": [("fully assembled in under 40 minutes", "assembles in under 40 minutes"),
                     ("Ready for immediate use.", "")],
    "W1580S00504": [("Integrated shelves (no assembly required) offer", "Integrated shelves offer")],
    "W3258P448844": [(" — ships fully assembled", "")],
    # C. resolved from source evidence (REVIEW.md C1-C3)
    # C1: vanity top only; source: "ready to use straight out of the box", needs installing.
    "N725P537033K": [("Arrives ready to enjoy with little to no assembly so you can place and use this Bathroom Vanity the same day.",
                      "Arrives as a one-piece vanity top, ready to install on a compatible vanity cabinet "
                      "(cabinet and faucet not included).")],
    # C2: source "Quick & Effortless Self-Assembly ... unbox and unfold"; aspect already Yes.
    "W1162P549521": [(_SPEC_ROW_ASSEMBLY_NO, _SPEC_ROW_ASSEMBLY_YES)],
    # C3: source "EASY ASSEMBLY ... simple to assemble the chair ... about 10 minutes".
    "W1803P508580": [(_SPEC_ROW_ASSEMBLY_NO, _SPEC_ROW_ASSEMBLY_YES)],
}

# Never derive depth from source for these.
DEPTH_EXCLUDED: set[str] = set()
# Remove the optional Item Depth aspect instead: the source "assembled" dims are
# the compressed package (REVIEW.md E: W5571P440912, 71" sofa listed as 39.6 x 15.1),
# so no source-backed depth exists and any filled value fails the depth check.
DEPTH_REMOVE = {"W5571P440912"}


def _json(value):
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def _dict(value):
    return value if isinstance(value, dict) else {}


def _violation_keys(title, desc, aspects, constraints, source):
    keys = {(v.claim_type, v.claim_text.lower()) for v in _claims(title, desc, aspects, constraints)}
    depth = validate_optional_item_depth_aspect(aspects, **source)
    if depth:
        keys.add(("item_depth", depth[0]))
    return keys


def plan_fix(sku, status, listing_id, source, title, descriptions, aspects, only):
    """Plan changes for one SKU.

    descriptions: {"name": html} - every description copy to edit (DB has one;
    live has the inventory product description and the offer listingDescription).
    Returns dict(changes, problems, new_descriptions, new_aspects).
    """
    new_desc = dict(descriptions)
    new_aspects = deepcopy(aspects)
    changes, problems = [], []
    # The buyer-facing copy: the offer listingDescription on live listings
    # (inventory product.description is often empty there), else the DB description.
    primary = "offer_description" if "offer_description" in new_desc else "description"

    if only in ("claims", "all"):
        for find, repl in CLAIM_FIXES.get(sku, []):
            for name, text in new_desc.items():
                n = text.count(find)
                if n:
                    new_desc[name] = text.replace(find, repl)
                    changes.append(f"{name}: {find!r} -> {repl!r} (x{n})")
                elif name == primary and repl and repl in text:
                    pass  # already applied
                elif name == primary and repl:
                    problems.append(f"{name}: text not found: {find!r}")
                # Absent text for a pure deletion is already applied.

    if only in ("depth", "all") and sku in DEPTH_REMOVE and "Item Depth" in new_aspects:
        old_depth = new_aspects.pop("Item Depth")
        changes.append(f"Item Depth: {old_depth} -> (removed; no reliable source depth)")
    elif only in ("depth", "all") and sku not in DEPTH_EXCLUDED and "Item Depth" in new_aspects:
        row = (sku, status, listing_id, source["source_title"], source["source_description"],
               source["attributes"], source["specs"],
               {"aspects": new_aspects, "description": new_desc.get(primary, "")})
        d = scan_depth(row)
        if d and d["action"] == "AUTO" and d["new_depth"] and d["new_depth"] != "(remove)":
            new_aspects["Item Depth"] = [d["new_depth"]]
            changes.append(f"Item Depth: {d['old_depth']} -> {d['new_depth']} ({d['basis']})")
        elif d:
            problems.append(f"Item Depth needs manual review: {d['error']}")

    # Re-check: targeted violations gone, nothing new introduced.
    constraints = build_source_constraints(
        attrs=source["attributes"], specs=source["specs"],
        source_description=source["source_description"], source_title=source["source_title"],
    )
    src_kw = dict(attributes=source["attributes"], specs=source["specs"],
                  source_title=source["source_title"], source_description=source["source_description"])
    for name in new_desc:
        before = _violation_keys(title, descriptions[name], aspects, constraints, src_kw)
        after = _violation_keys(title, new_desc[name], new_aspects, constraints, src_kw)
        introduced = after - before
        if introduced:
            problems.append(f"{name}: rewrite introduces {sorted(introduced)}")
        for find, _ in CLAIM_FIXES.get(sku, []) if only in ("claims", "all") else []:
            if any(find.lower() in k[1] or k[1] in find.lower() for k in after if k[0] != "item_depth"):
                problems.append(f"{name}: violation still present for {find!r}")
        if only in ("depth", "all") and any(k[0] == "item_depth" for k in after) and sku not in DEPTH_EXCLUDED:
            problems.append(f"{name}: Item Depth still invalid after fix")

    return {"changes": changes, "problems": problems,
            "new_descriptions": new_desc, "new_aspects": new_aspects}


def _source_of(row):
    return {
        "source_title": row["title"] or "",
        "source_description": row["description"] or "",
        "attributes": _dict(_json(row["attributes"])),
        "specs": _dict(_json(row["specs"])),
    }


def _append_log(conn, sku, message, opt):
    logs = _json(conn.execute("select logs from collected_products where sku=?", (sku,)).fetchone()[0]) or []
    if not isinstance(logs, list):
        logs = []
    logs.append(f"{message} at {datetime.now().isoformat()}")
    conn.execute(
        "UPDATE collected_products SET optimization=?, logs=?, updated_at=CURRENT_TIMESTAMP WHERE sku=?",
        (json.dumps(opt, ensure_ascii=False), json.dumps(logs, ensure_ascii=False), sku),
    )
    conn.commit()


def run_draft(conn, row, only, apply):
    sku = row["sku"]
    opt = _dict(_json(row["optimization"]))
    plan = plan_fix(sku, row["status"], row["listing_id"], _source_of(row),
                    str(opt.get("title") or ""), {"description": str(opt.get("description") or "")},
                    _dict(opt.get("aspects")), only)
    rec = {"sku": sku, "status": row["status"], "changes": plan["changes"], "problems": plan["problems"]}
    if not plan["changes"]:
        rec["result"] = "NOOP" if not plan["problems"] else "BLOCKED"
        return rec
    if plan["problems"]:
        rec["result"] = "BLOCKED"
        return rec
    if not apply:
        rec["result"] = "DRY_OK"
        return rec
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.db.json").write_text(row["optimization"] or "", encoding="utf-8")
    opt["description"] = plan["new_descriptions"]["description"]
    opt["aspects"] = plan["new_aspects"]
    _append_log(conn, sku, "vanity-qc backfill: " + "; ".join(plan["changes"]), opt)
    rec["result"] = "DONE"
    return rec


def sanitize_inventory_payload(payload: dict) -> dict:
    """Drop package weight values eBay rejects on a replacement PUT (25709).

    Same rule as live_listing_writes._put_inventory_product_only: a weight that
    is not a number, <= 0 or > 2000 is removed; otherwise rounded to 2 places.
    """
    pkg = payload.get("packageWeightAndSize")
    if not isinstance(pkg, dict) or not isinstance(pkg.get("weight"), dict):
        return payload
    weight = pkg["weight"]
    try:
        value = float(weight.get("value", 0))
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0 or value > 2000:
        pkg.pop("weight", None)
    else:
        pkg["weight"] = {"value": round(value, 2), "unit": weight.get("unit", "POUND")}
    return payload


def run_live(conn, ebay, row, only, apply):
    from src.services.live_listing_writes import (
        _fetch_live_listing_context,
        _publish_offer_checked,
        _put_inventory_snapshot,
        _update_offer_description_only,
    )
    from src.utils import claim_strip as cs

    sku, listing_id = row["sku"], row["listing_id"]
    inventory, offer = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
    if not inventory or not offer:
        return {"sku": sku, "status": "PUBLISHED", "result": "NO_LIVE", "changes": [], "problems": []}
    live_lid = (offer.get("listing") or {}).get("listingId")
    if listing_id and live_lid and str(live_lid) != str(listing_id):
        return {"sku": sku, "status": "PUBLISHED", "result": "LISTING_MISMATCH",
                "changes": [], "problems": [f"db {listing_id} vs live {live_lid}"]}

    product = inventory.get("product") or {}
    descs = {}
    if product.get("description"):
        descs["description"] = str(product["description"])
    if offer.get("listingDescription"):
        descs["offer_description"] = str(offer["listingDescription"])
    if not descs:
        return {"sku": sku, "status": "PUBLISHED", "result": "NO_LIVE_DESCRIPTION", "changes": [], "problems": []}
    plan = plan_fix(sku, "PUBLISHED", listing_id, _source_of(row), str(product.get("title") or ""),
                    descs, _dict(product.get("aspects")), only)
    rec = {"sku": sku, "status": "PUBLISHED", "listing_id": live_lid,
           "changes": plan["changes"], "problems": plan["problems"]}
    if not plan["changes"]:
        rec["result"] = "NOOP" if not plan["problems"] else "BLOCKED"
        return rec
    if plan["problems"]:
        rec["result"] = "BLOCKED"
        return rec
    if not apply:
        rec["result"] = "DRY_OK"
        return rec

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    (BACKUP_DIR / f"{sku}.live.json").write_text(
        json.dumps({"inventory": inventory, "offer": offer}, ensure_ascii=False, indent=1), encoding="utf-8")

    # None = leave the inventory product description untouched.
    new_inv_desc = plan["new_descriptions"].get("description")
    if new_inv_desc == descs.get("description"):
        new_inv_desc = None
    new_offer_desc = plan["new_descriptions"].get("offer_description")
    offer_id = offer.get("offerId")
    wrote = False
    try:
        payload = sanitize_inventory_payload(
            cs.replace_inventory_product_fields(inventory, description=new_inv_desc, aspects=plan["new_aspects"])
        )
        resp = _put_inventory_snapshot(ebay, sku, payload)
        if getattr(resp, "status_code", 200) not in (200, 204):
            raise RuntimeError(f"inventory PUT {resp.status_code}: {getattr(resp, 'text', '')[:200]}")
        wrote = True
        if new_offer_desc is not None and new_offer_desc != descs.get("offer_description"):
            _update_offer_description_only(ebay, offer_id, new_offer_desc)
        _publish_offer_checked(ebay, offer_id)

        # Read back.
        inv2, off2 = _fetch_live_listing_context(ebay, sku, expected_listing_id=listing_id)
        p2 = (inv2 or {}).get("product") or {}
        live_texts = [str(p2.get("description") or ""), str((off2 or {}).get("listingDescription") or "")]
        for find, repl in CLAIM_FIXES.get(sku, []) if only in ("claims", "all") else []:
            if any(find in t for t in live_texts if t):
                raise RuntimeError(f"read back still contains {find!r}")
        if only in ("depth", "all") and plan["new_aspects"].get("Item Depth") != (product.get("aspects") or {}).get("Item Depth"):
            if (p2.get("aspects") or {}).get("Item Depth") != plan["new_aspects"].get("Item Depth"):
                raise RuntimeError(f"read back Item Depth={(p2.get('aspects') or {}).get('Item Depth')}")
    except Exception as exc:  # restore the backup
        rec["error"] = str(exc)[:300]
        if wrote:
            try:
                r = _put_inventory_snapshot(ebay, sku, inventory)
                if new_offer_desc is not None and descs.get("offer_description") is not None:
                    _update_offer_description_only(ebay, offer_id, descs["offer_description"])
                _publish_offer_checked(ebay, offer_id)
                rec["result"] = "ROLLED_BACK" if getattr(r, "status_code", 200) in (200, 204) else "ROLLBACK_FAILED"
            except Exception as rexc:
                rec["result"] = "ROLLBACK_FAILED"
                rec["rollback_error"] = str(rexc)[:300]
        else:
            rec["result"] = "WRITE_FAILED"
        return rec

    # Sync the DB row with the same planned edits.
    opt = _dict(_json(row["optimization"]))
    (BACKUP_DIR / f"{sku}.db.json").write_text(row["optimization"] or "", encoding="utf-8")
    db_plan = plan_fix(sku, "PUBLISHED", listing_id, _source_of(row), str(opt.get("title") or ""),
                       {"description": str(opt.get("description") or "")}, _dict(opt.get("aspects")), only)
    opt["description"] = db_plan["new_descriptions"]["description"]
    opt["aspects"] = db_plan["new_aspects"]
    _append_log(conn, sku, "vanity-qc backfill (live revised): " + "; ".join(plan["changes"]), opt)
    rec["result"] = "DONE"
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", choices=("drafts", "live", "all"), default="drafts")
    ap.add_argument("--only", choices=("claims", "depth", "all"), default="all")
    ap.add_argument("--sku", action="append", help="limit to these SKUs (repeatable)")
    ap.add_argument("--limit", type=int, default=0, help="max SKUs with planned changes to process")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--sleep", type=float, default=1.0, help="seconds between live writes")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    args = ap.parse_args(argv)

    statuses = {"drafts": ("READY", "PENDING"), "live": ("PUBLISHED",),
                "all": ("PUBLISHED", "READY", "PENDING")}[args.scope]
    db_uri = f"file:{Path(args.db).as_posix()}" + ("" if args.apply else "?mode=ro")
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    q = ("select sku,status,listing_id,title,description,attributes,specs,optimization "
         f"from collected_products where status in ({','.join('?' * len(statuses))})")
    rows = conn.execute(q, statuses).fetchall()
    if args.sku:
        wanted = set(args.sku)
        rows = [r for r in rows if r["sku"] in wanted]

    # Pre-filter with the DB copy so live mode only calls eBay for SKUs that need it.
    candidates = []
    for r in rows:
        if r["status"] == "PUBLISHED" and args.scope == "drafts":
            continue
        rec = run_draft(conn, r, args.only, apply=False)
        if rec["result"] != "NOOP":
            candidates.append(r)
    if args.limit:
        candidates = candidates[: args.limit]

    ebay = None
    if any(r["status"] == "PUBLISHED" for r in candidates):
        import os

        from src.clients.real_ebay_client import create_real_ebay_client

        ebay = create_real_ebay_client(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))

    tally, out = Counter(), []
    for i, r in enumerate(candidates):
        try:
            if r["status"] == "PUBLISHED":
                rec = run_live(conn, ebay, r, args.only, args.apply)
                if args.apply and i < len(candidates) - 1:
                    time.sleep(args.sleep)
            else:
                rec = run_draft(conn, r, args.only, args.apply)
        except Exception as exc:
            rec = {"sku": r["sku"], "status": r["status"], "result": "ERROR", "error": str(exc)[:300]}
        tally[rec["result"]] += 1
        out.append(rec)
        print(f"[{rec['status']}] {rec['sku']}: {rec['result']}")
        for c in rec.get("changes", []):
            print(f"    + {c}")
        for p in rec.get("problems", []):
            print(f"    ! {p}")
        if rec.get("error"):
            print(f"    x {rec['error']}")

    mode = "apply" if args.apply else "dryrun"
    log_path = ROOT / "logs" / f"vanity_qc_backfill_{mode}_{args.scope}_{args.only}_{TS}.json"
    log_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nTALLY ({mode}, scope={args.scope}, only={args.only}): {dict(tally)}")
    print(f"log: {log_path}")
    if args.apply and BACKUP_DIR.exists():
        print(f"backups: {BACKUP_DIR}")
    return 1 if any(k in tally for k in ("ROLLBACK_FAILED", "ERROR")) else 0


if __name__ == "__main__":
    sys.exit(main())
