#!/usr/bin/env python3
"""Collect newest in-stock GIGA catalog SKUs via DaJian Open API into COLLECTED."""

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
from src.services.auto_technical_prompt import _PART_SIGNALS, _phrase_match  # noqa: E402
from src.utils.copy_skip_gate import evaluate_copy_skip, seller_is_blacklisted  # noqa: E402
from src.utils.report_images import normalize_image_list  # noqa: E402
from src.utils.title_sanitizer import strip_supplier_brand_prefix  # noqa: E402

_VEHICLE_PART_SIGNALS = tuple(x for x in _PART_SIGNALS if x != "mirror")

_TOOL_CANDIDATE_RE = re.compile(
    r"\b(?:farm\s+jack|floor\s+jack|bottle\s+jack|transmission\s+jack|pallet\s+jack|"
    r"scissor\s+jack|shop\s+press|hydraulic\s+press|engine\s+stand|engine\s+hoist|"
    r"shop\s+crane|gantry\s+crane|creeper|pipe\s+bender|tube\s+bender|sandblaster|"
    r"sand\s+blaster|saw\s*horse|work\s+stand|router\s+table|router\s+lift|miter\s+saw\s+stand|"
    r"table\s+saw\s+stand|tool\s+chest|tool\s+cabinet|tool\s+cart|workbench|work\s+bench|"
    r"welding\s+table|welding\s+cart|air\s+compressor|torque\s+wrench|impact\s+wrench|"
    r"bolt\s+cutter|compact\s+bender|draw\s*knife|debarking\s+tool|bead\s+breaker|spring\s+compressor|drum\s+dolly|moving\s+dolly|"
    r"hose\s+crimper|hydraulic\s+pump|winch|chain\s+hoist|anvil|bench\s+vise|"
    r"drill\s+press|bandsaw|band\s+saw|tile\s+cutter|rebar\s+bender|sheet\s+metal|"
    r"parts\s+washer|oil\s+drain|waste\s+oil)\b",
    re.IGNORECASE,
)

_NON_TOOL_NOISE_RE = re.compile(
    r"\b(?:sofa|couch|loveseat|vanity|nightstand|bed\s+frame|bunk\s+bed|"
    r"dining\s+chair|patio\s+chair|cat\s+tree|dog\s+crate)\b",
    re.IGNORECASE,
)


def _is_tool_candidate(title: str = "", category_path: str = "", description: str = "") -> bool:
    if _is_vehicle_only_item(title=title, category_path=category_path, description=description):
        return False
    blob = f"{title} {category_path}"
    if _NON_TOOL_NOISE_RE.search(blob):
        return False
    return bool(_TOOL_CANDIDATE_RE.search(blob))


def _is_vehicle_only_item(title: str = "", category_path: str = "", description: str = "") -> bool:
    low_cat = str(category_path or "").lower()
    if any(k in low_cat for k in ("automotive", "motorcycle", "vehicle parts", "car & truck")):
        return True
    low_title = str(title or "").lower()
    if _phrase_match(low_title, _VEHICLE_PART_SIGNALS):
        return True
    return False


def _build_description(detail: dict) -> str:
    """Store the same source text the daily source refresh would store.

    Returning only the API ``description`` dropped the supplier's feature
    bullets and carton count, so assembly wording first appeared after publish.
    """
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
    pages: int = 8,
    mode: str = "all",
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

        page_size = 500 if mode == "tool" else 100
        effective_pages = max(1, pages if (mode != "tool" or pages != 8) else 20)
        candidates: list[str] = []
        seen: set[str] = set()
        for page in range(1, effective_pages + 1):
            recs = dj.get_product_list(page=page, page_size=page_size, sort=4)
            if not recs:
                break
            for rec in recs:
                sku = str((rec or {}).get("sku") or "").strip()
                title = str((rec or {}).get("productName") or "")
                if not sku or sku in existing_skus or sku in seen or seller_is_blacklisted(sku):
                    continue
                if mode == "tool":
                    if not _is_tool_candidate(title=title):
                        continue
                elif _is_vehicle_only_item(title=title):
                    continue
                seen.add(sku)
                candidates.append(sku)
            if len(candidates) >= limit * 10:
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
                if not clean_title or (
                    not _is_tool_candidate(
                        title=clean_title,
                        category_path=str(detail.get("categoryPath") or ""),
                        description=str(detail.get("description") or ""),
                    )
                    if mode == "tool"
                    else _is_vehicle_only_item(
                        title=clean_title,
                        category_path=str(detail.get("categoryPath") or ""),
                        description=str(detail.get("description") or ""),
                    )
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
                    "source": "giga_api_new_arrivals",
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
                            json.dumps([f"Collected via GIGA API at {now_iso}"], ensure_ascii=False),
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
    parser = argparse.ArgumentParser(description="Collect new GIGA arrivals via Open API")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--min-stock", type=int, default=5)
    parser.add_argument("--pages", type=int, default=8)
    parser.add_argument("--mode", choices=("all", "tool"), default="all")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    skus = collect_new_arrivals(
        limit=args.limit,
        min_stock=args.min_stock,
        pages=args.pages,
        mode=args.mode,
        dry_run=args.dry_run,
    )
    print(",".join(skus))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
