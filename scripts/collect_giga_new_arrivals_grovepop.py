#!/usr/bin/env python3
"""Collect newest in-stock GIGA outdoor/garden/pet SKUs via DaJian Open API for GrovePop."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

from src.clients.dajian_client import (  # noqa: E402
    DaJianClient,
    extract_available_inventory_quantity,
    extract_product_video_urls,
    resolve_supplier_unit_prices,
)
from src.services.source_refresh import build_source_snapshot  # noqa: E402
from src.utils.copy_skip_gate import evaluate_copy_skip, seller_is_blacklisted  # noqa: E402
from src.utils.report_images import normalize_image_list  # noqa: E402
from src.utils.title_sanitizer import strip_supplier_brand_prefix  # noqa: E402

_GROVEPOP_NICHE_RE = re.compile(
    r"\b(?:outdoor|garden|patio|yard|lawn|planter|flower\s+pot|raised\s+bed|"
    r"fence|gazebo|pergola|greenhouse|grill|bbq|barbecue|hammock|hose\s+reel|"
    r"sprayer|leaf\s+blower|mower|wheelbarrow|wagon\s+cart|storage\s+shed|"
    r"dog|puppy|cat|pet|kennel|crate|birdbath|composter|fire\s+pit|"
    r"porch|deck\s+box|awning|trellis)\b",
    re.IGNORECASE,
)
_GROVEPOP_EXCLUDE_RE = re.compile(
    r"\b(?:running\s+board|trailer\s+hitch|bumper|fender|caliper|headlight|"
    r"tail\s+light|torque\s+wrench|impact\s+wrench|socket\s+set|brake|exhaust|"
    r"radiator|intercooler|bolt\s+cutter|router\s+lift)\b",
    re.IGNORECASE,
)


def _is_grovepop_candidate(title: str, category_path: str = "", description: str = "") -> bool:
    blob = f"{title} {category_path}"
    if _GROVEPOP_EXCLUDE_RE.search(f"{blob} {description}"):
        return False
    return bool(_GROVEPOP_NICHE_RE.search(blob))


def _build_description(detail: dict) -> str:
    """Store the same source text the daily source refresh would store."""
    snapshot = build_source_snapshot(detail)
    if snapshot is not None and snapshot.description_html:
        return snapshot.description_html
    raw = str(detail.get("description") or "").strip()
    if raw:
        return raw
    chars = [str(x).strip() for x in (detail.get("characteristics") or []) if str(x).strip()]
    attrs = detail.get("attributes") if isinstance(detail.get("attributes"), dict) else {}
    blocks = []
    if chars:
        blocks.append("<h3>Key Features</h3><ul>" + "".join(f"<li>{html.escape(c)}</li>" for c in chars[:12]) + "</ul>")
    if attrs:
        blocks.append(
            "<h3>Specifications</h3><ul>"
            + "".join(f"<li><strong>{html.escape(str(k))}:</strong> {html.escape(str(v))}</li>" for k, v in attrs.items())
            + "</ul>"
        )
    return "".join(blocks)


def _extract_unit_val(val) -> str:
    try:
        f = float(val)
        return f"{f:.2f}".rstrip("0").rstrip(".") if f > 0 else ""
    except (TypeError, ValueError):
        return ""


def collect_new_arrivals(
    *,
    limit: int = 10,
    min_stock: int = 5,
    pages: int = 12,
    dry_run: bool = False,
) -> list[str]:
    key = os.getenv("DAJIAN_API_KEY", "").strip()
    secret = os.getenv("DAJIAN_API_SECRET", "").strip()
    if not key or not secret:
        raise RuntimeError("Missing DAJIAN_API_KEY / DAJIAN_API_SECRET")

    dj = DaJianClient(key, secret)
    db_path = PROJECT_ROOT / "ebay_collection.db"
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        existing_skus = {
            str(r[0]).strip()
            for r in conn.execute("SELECT sku FROM collected_products").fetchall()
            if r[0]
        }

        candidates: list[str] = []
        seen: set[str] = set()
        for page in range(1, max(1, pages) + 1):
            recs = dj.get_product_list(page=page, page_size=100, sort=4)
            if not recs:
                break
            for rec in recs:
                sku = str((rec or {}).get("sku") or "").strip()
                title = str((rec or {}).get("productName") or "")
                if not sku or sku in existing_skus or sku in seen or seller_is_blacklisted(sku):
                    continue
                if not _is_grovepop_candidate(title):
                    continue
                seen.add(sku)
                candidates.append(sku)
            if len(candidates) >= limit * 8:
                break

        collected: list[str] = []
        now_iso = datetime.now(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        for start in range(0, len(candidates), 40):
            if len(collected) >= limit:
                break
            chunk = candidates[start : start + 40]
            inv_list = dj.get_inventory(chunk) or []
            inv_map = {str(x.get("sku") or ""): extract_available_inventory_quantity(x) for x in inv_list if isinstance(x, dict)}
            stocked = [s for s in chunk if inv_map.get(s, 0) >= min_stock]
            if not stocked:
                continue

            details = {str(d.get("sku") or ""): d for d in (dj.get_product_details(stocked) or []) if isinstance(d, dict)}
            prices = {str(p.get("sku") or ""): p for p in (dj.get_product_prices(stocked) or []) if isinstance(p, dict)}

            for sku in stocked:
                if len(collected) >= limit:
                    break
                detail = details.get(sku) or {}
                if not detail or detail.get("skuAvailable") is False:
                    continue
                raw_title = str(detail.get("productName") or "").strip()
                clean_title, _, _ = strip_supplier_brand_prefix(raw_title)
                if not clean_title or not _is_grovepop_candidate(
                    clean_title,
                    str(detail.get("categoryPath") or ""),
                    str(detail.get("description") or ""),
                ):
                    continue

                imgs = normalize_image_list(
                    ([detail.get("mainImageUrl")] if detail.get("mainImageUrl") else []) + list(detail.get("imageUrls") or []),
                    max_images=24,
                )
                if len(imgs) < 3:
                    continue

                price_info = prices.get(sku) or {}
                unit_prices = resolve_supplier_unit_prices(price_info)
                unit_cost = unit_prices.get("effective_price") or 0.0
                ship_cost = float(price_info.get("shippingFee") or 0.0) if price_info.get("shippingFee") else 0.0
                if unit_cost <= 0:
                    continue

                attrs = dict(detail.get("attributes") or {}) if isinstance(detail.get("attributes"), dict) else {}
                if detail.get("mainMaterial") and "Main Material" not in attrs:
                    attrs["Main Material"] = detail["mainMaterial"]
                if detail.get("mainColor") and "Main Color" not in attrs:
                    attrs["Main Color"] = detail["mainColor"]
                for k_api, k_attr in (
                    ("assembledLength", "Assembled Length (in.)"),
                    ("assembledWidth", "Assembled Width (in.)"),
                    ("assembledHeight", "Assembled Height (in.)"),
                    ("assembledWeight", "Product Weight (lbs.)"),
                ):
                    v = _extract_unit_val(detail.get(k_api))
                    if v and k_attr not in attrs:
                        attrs[k_attr] = v

                specs = {
                    "source": "giga_api_grovepop_arrivals",
                    "giga_first_arrival": detail.get("firstArrivalDate") or "",
                    "Package Length (in.)": _extract_unit_val(detail.get("length")),
                    "Package Width (in.)": _extract_unit_val(detail.get("width")),
                    "Package Height (in.)": _extract_unit_val(detail.get("height")),
                    "Package Weight (lbs.)": _extract_unit_val(detail.get("weight")),
                }
                specs = {k: v for k, v in specs.items() if v}
                desc = _build_description(detail)
                videos = extract_product_video_urls(detail)
                url = f"https://www.gigab2b.com/index.php?route=product/search&search={sku}"

                skip_verdict = evaluate_copy_skip(
                    sku=sku,
                    product_price=unit_cost,
                    shipping=ship_cost,
                    is_oversize=bool(detail.get("overSizeFlag")),
                    attributes=attrs,
                    specs=specs,
                    description=desc,
                    title=clean_title,
                    include_market=False,
                    dims_mode="require",
                )
                if skip_verdict.skip:
                    continue

                if not dry_run:
                    conn.execute(
                        """
                        INSERT INTO collected_products
                          (sku, title, price, shipping, stock, url, images, videos, description,
                           attributes, specs, cost_breakdown, status, logs, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'COLLECTED', ?, ?, ?)
                        """,
                        (
                            sku,
                            clean_title,
                            float(unit_cost),
                            float(ship_cost),
                            int(inv_map.get(sku, 0)),
                            url,
                            json.dumps(imgs, ensure_ascii=False),
                            json.dumps(videos, ensure_ascii=False),
                            desc,
                            json.dumps(attrs, ensure_ascii=False),
                            json.dumps(specs, ensure_ascii=False),
                            json.dumps({"supplier_price": unit_cost, "list_price": unit_prices.get("list_price")}, ensure_ascii=False),
                            json.dumps([f"Collected via GrovePop GIGA API at {now_iso}"], ensure_ascii=False),
                            now_iso,
                            now_iso,
                        ),
                    )
                collected.append(sku)
            time.sleep(0.5)
        if not dry_run and collected:
            conn.commit()
        return collected
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect new GrovePop outdoor/garden GIGA arrivals via Open API")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--min-stock", type=int, default=5)
    parser.add_argument("--pages", type=int, default=12)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    skus = collect_new_arrivals(
        limit=args.limit,
        min_stock=args.min_stock,
        pages=args.pages,
        dry_run=args.dry_run,
    )
    print(",".join(skus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
