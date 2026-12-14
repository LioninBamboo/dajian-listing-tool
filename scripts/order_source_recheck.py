#!/usr/bin/env python3
"""Order-triggered source recheck — the last window to stop a refund.

When an order comes in, immediately re-fetch the GIGA/Dajian source for the
sold SKU, refresh the local snapshot, and diff the live eBay listing's claims
(dimensions, material, features) against the supplier's *current* truth.
Critical mismatches are emailed right away so the seller can contact the buyer
or adjust the listing before shipment.

Usage:
  python scripts/order_source_recheck.py                     # last 26h of orders
  python scripts/order_source_recheck.py --hours-back 4      # scheduled (2h cadence)
  python scripts/order_source_recheck.py --dry-run           # no DB writes, no email
  python scripts/order_source_recheck.py --sku W3636P456662  # force-check one SKU
"""

import argparse
import io
import json
import re
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name)
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")
    elif getattr(_stream, "buffer", None) is not None:
        setattr(
            sys,
            _stream_name,
            io.TextIOWrapper(_stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
        )

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

DB_PATH = ROOT / "ebay_collection.db"
LOG_DIR = ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)

import os  # noqa: E402

from src.services.source_refresh import refresh_skus  # noqa: E402
from src.utils.claim_diff_engine import build_source_constraints, detect_claim_violations  # noqa: E402
from src.utils.dimension_helpers import validate_optional_item_depth_aspect  # noqa: E402
from src.services.listing_qc import resolve_qc_profile  # noqa: E402
from src.utils.source_spec_consistency import find_source_spec_consistency_issues  # noqa: E402
from src.utils.store_profile import get_store_profile  # noqa: E402

_EBAY_NS = "{urn:ebay:apis:eBLBaseComponents}"

# Live measurement aspects vs fresh source attributes, with tolerance.
_MEASUREMENT_CHECKS = (
    ("Item Length", "Assembled Length (in.)", 1.0),
    ("Item Width", "Assembled Width (in.)", 1.0),
    ("Item Height", "Assembled Height (in.)", 1.0),
    ("Item Weight", "Product Weight (lbs.)", 2.0),
)


def _source_dims_are_box_dims(attributes: dict, specs: dict, titles: str) -> str:
    """Detail string when the source "assembled" L/W/H are really the carton.

    Same guard as audit_fix_active_listings' suspect_source_dimensions: the
    assembled axes equal the package axes and the title claims a size well
    beyond them.  A source refresh on 2026-12-03 turned W5571P440910/912/913
    (71" sofas) into 39.6 x 15.1 x 14.5 this way; the live 71 x 36 x 16 was
    right and the drift alarm was false.
    """
    assembled = [_first_float(attributes.get(f"Assembled {axis} (in.)")) for axis in ("Length", "Width", "Height")]
    package = [_first_float((specs or {}).get(f"Package {axis} (in.)")) for axis in ("Length", "Width", "Height")]
    if any(v is None for v in assembled + package):
        return ""
    if any(abs(a - b) > 0.15 for a, b in zip(assembled, package)):
        return ""
    # Equal on all three axes is the carton, with or without a bigger title
    # claim (2026-12-13: 8 furniture listings had no inch figure in the title).
    title_inches = [float(m) for m in re.findall(r'(\d{2,3}(?:\.\d+)?)\s*(?:"|inch|in\b)', titles.lower())]
    claim = (
        f"but title claims {max(title_inches):g}\" "
        if title_inches and max(title_inches) > max(assembled) + 5
        else ""
    )
    return (
        f"Source assembled dims {assembled} equal package dims {claim}"
        "— supplier likely filled box dims; L/W/H drift check skipped"
    )


def parse_orders_xml(xml_text: str) -> tuple[list[dict], bool]:
    """Parse a GetOrders response into [{order_id, sku, item_id, created}] rows.

    Returns (rows, has_more_pages). Raises RuntimeError on an API failure Ack.
    """
    root = ET.fromstring(xml_text)
    ack = (root.findtext(f"{_EBAY_NS}Ack") or "").strip()
    if ack not in ("Success", "Warning"):
        short = root.findtext(f".//{_EBAY_NS}Errors/{_EBAY_NS}ShortMessage") or "unknown error"
        raise RuntimeError(f"GetOrders Ack={ack}: {short}")

    rows: list[dict] = []
    for order in root.iter(f"{_EBAY_NS}Order"):
        order_id = (order.findtext(f"{_EBAY_NS}OrderID") or "").strip()
        created = (order.findtext(f"{_EBAY_NS}CreatedTime") or "").strip()
        for txn in order.iter(f"{_EBAY_NS}Transaction"):
            sku = (
                txn.findtext(f"{_EBAY_NS}Variation/{_EBAY_NS}SKU")
                or txn.findtext(f"{_EBAY_NS}Item/{_EBAY_NS}SKU")
                or ""
            ).strip()
            item_id = (txn.findtext(f"{_EBAY_NS}Item/{_EBAY_NS}ItemID") or "").strip()
            if sku:
                rows.append({"order_id": order_id, "sku": sku, "item_id": item_id, "created": created})

    has_more = (root.findtext(f"{_EBAY_NS}HasMoreOrders") or "").strip().lower() == "true"
    return rows, has_more


def fetch_recent_orders(trading_client, hours_back: float) -> list[dict]:
    now = datetime.now(timezone.utc)
    time_from = (now - timedelta(hours=hours_back)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    time_to = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    rows: list[dict] = []
    page = 1
    while True:
        payload = f"""
            <CreateTimeFrom>{time_from}</CreateTimeFrom>
            <CreateTimeTo>{time_to}</CreateTimeTo>
            <OrderRole>Seller</OrderRole>
            <OrderStatus>All</OrderStatus>
            <Pagination>
                <EntriesPerPage>100</EntriesPerPage>
                <PageNumber>{page}</PageNumber>
            </Pagination>
        """
        page_rows, has_more = parse_orders_xml(trading_client.call("GetOrders", payload))
        rows.extend(page_rows)
        if not has_more or page >= 20:
            break
        page += 1
    return rows


def ensure_recheck_table(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_recheck_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            checked_at TEXT DEFAULT CURRENT_TIMESTAMP,
            issues_json TEXT,
            alerted INTEGER DEFAULT 0,
            UNIQUE(order_id, sku)
        )
        """
    )
    conn.commit()


def already_checked(conn, order_id: str, sku: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM order_recheck_log WHERE order_id = ? AND sku = ?", (order_id, sku)
    ).fetchone()
    return row is not None


def _make_trading_client():
    """Trading API client (wraps the XML EbayClient, not RealEbayClient)."""
    from src.clients.ebay_client import EbayClient
    from src.clients.ebay_trading_client import EbayTradingClient

    ebay = EbayClient(
        os.getenv("EBAY_APP_ID"),
        os.getenv("EBAY_CERT_ID"),
        os.getenv("EBAY_DEV_ID"),
        env="production",
    )
    return EbayTradingClient(ebay)


def _aspect_first(aspects: dict, key: str) -> str:
    value = aspects.get(key)
    if isinstance(value, list):
        return str(value[0]).strip() if value else ""
    return str(value or "").strip()


def _first_float(text: str):
    match = re.search(r"(\d+(?:\.\d+)?)", str(text or ""))
    return float(match.group(1)) if match else None


def _parse_page_item(xml_text: str) -> dict | None:
    """Title / description / item specifics of a GetItem response (the buyer page)."""
    root = ET.fromstring(xml_text)
    item = root.find(f"{_EBAY_NS}Item")
    if item is None:
        return None
    aspects: dict[str, list[str]] = {}
    specifics = item.find(f"{_EBAY_NS}ItemSpecifics")
    for nvl in (specifics.findall(f"{_EBAY_NS}NameValueList") if specifics is not None else []):
        name = (nvl.findtext(f"{_EBAY_NS}Name") or "").strip()
        values = [v.text.strip() for v in nvl.findall(f"{_EBAY_NS}Value") if v.text]
        if name and values:
            aspects[name] = values
    return {
        "title": (item.findtext(f"{_EBAY_NS}Title") or "").strip(),
        "description": item.findtext(f"{_EBAY_NS}Description") or "",
        "aspects": aspects,
    }


def _get_item_xml(trading, listing_id: str) -> str:
    # ItemSpecifics only come back with IncludeItemSpecifics; get_item() omits it.
    if hasattr(trading, "call"):
        return trading.call(
            "GetItem",
            f"<ItemID>{listing_id}</ItemID><DetailLevel>ReturnAll</DetailLevel>"
            "<IncludeItemSpecifics>true</IncludeItemSpecifics>",
        )
    return trading.get_item(listing_id)


def _fetch_page_content(trading, listing_id: str) -> dict | None:
    if trading is None or not listing_id:
        return None
    try:
        page = _parse_page_item(_get_item_xml(trading, listing_id))
    except Exception:
        return None
    if not page or not page["title"]:
        return None
    return {**page, "source": "page"}


def _fetch_live_content(ebay_client, sku: str, listing_id: str, *, trading=None) -> dict | None:
    """What the buyer sees: the listing page (Trading GetItem) when a Trading
    client is given.  The page can differ from the inventory record — e.g. on
    leaves without a "Material" aspect eBay shows inventory Material as Frame
    Material (2026-12-13) — so inventory is only the fallback.  Without a
    Trading client: inventory first, then a GetItem fallback for
    Inventory-blind (Trading-created) listings."""
    page = _fetch_page_content(trading, listing_id)
    if page is not None:
        return page
    try:
        inventory = ebay_client.get_inventory_item(sku) or {}
    except Exception:
        inventory = {}
    product = inventory.get("product") or {}
    if product.get("title"):
        description = product.get("description") or ""
        if not description:
            # Buyers see the offer listingDescription; the main store leaves
            # inventory product.description empty.
            try:
                for offer in ebay_client.get_offers_by_sku(sku) or []:
                    if offer.get("listingDescription"):
                        description = offer["listingDescription"]
                        break
            except Exception:
                pass
        return {
            "title": product.get("title") or "",
            "description": description,
            "aspects": product.get("aspects") or {},
            "source": "inventory",
        }

    if not listing_id:
        return None
    try:
        page = _parse_page_item(_get_item_xml(trading or _make_trading_client(), listing_id))
    except Exception:
        return None
    return {**page, "source": "page"} if page else None


def _compat_vehicle_key(entry: dict) -> tuple[str, str, str]:
    props = {
        str(p.get("name") or "").strip().lower(): str(p.get("value") or "").strip()
        for p in (entry or {}).get("compatibilityProperties") or []
        if p.get("name")
    }
    return (
        props.get("year", ""),
        props.get("make", ""),
        props.get("model", ""),
    )


def _load_source_compatible_products(optimization_json: str | None) -> list[dict]:
    try:
        optimization = json.loads(optimization_json or "{}")
    except json.JSONDecodeError:
        optimization = {}
    if not isinstance(optimization, dict):
        return []
    motors = optimization.get("motorsCompatibility") or {}
    if not isinstance(motors, dict):
        return []
    products = motors.get("compatibleProducts") or []
    return products if isinstance(products, list) else []


def _fetch_live_compatible_products(ebay_client, sku: str, listing_id: str) -> list[dict]:
    live_entries: list[dict] = []
    try:
        payload = ebay_client.get_product_compatibility(sku) or {}
        live_entries = payload.get("compatibleProducts") or []
    except Exception:
        live_entries = []
    if live_entries:
        return live_entries
    if listing_id:
        try:
            return ebay_client.get_item_compatibility_motors(listing_id) or []
        except Exception:
            return []
    return []


def _check_fitment_drift(
    ebay_client,
    sku: str,
    listing_id: str,
    optimization_json: str | None,
) -> list[dict]:
    """Motors-only: live structured fitment must cover the source snapshot."""
    source_entries = _load_source_compatible_products(optimization_json)
    if not source_entries:
        return []

    live_entries = _fetch_live_compatible_products(ebay_client, sku, listing_id)
    if not live_entries:
        return [
            {
                "type": "fitment_missing_live",
                "severity": "CRITICAL",
                "detail": (
                    f"source has {len(source_entries)} fitment rows but live listing has none"
                ),
            }
        ]

    source_keys = {_compat_vehicle_key(entry) for entry in source_entries}
    live_keys = {_compat_vehicle_key(entry) for entry in live_entries}
    source_keys.discard(("", "", ""))
    live_keys.discard(("", "", ""))
    missing = source_keys - live_keys
    if missing and len(missing) >= max(1, len(source_keys) // 10):
        sample = ", ".join(f"{y} {mk} {md}" for y, mk, md in list(missing)[:3])
        return [
            {
                "type": "fitment_drift",
                "severity": "CRITICAL",
                "detail": (
                    f"live fitment missing {len(missing)}/{len(source_keys)} source vehicles "
                    f"(e.g. {sample})"
                ),
            }
        ]
    return []


def _branded_email_subject(prefix: str) -> str:
    brand = get_store_profile().brand_name
    return f"[{brand}] {prefix}"


def check_sku_against_fresh_source(conn, ebay_client, sku: str, *, trading=None) -> list[dict]:
    """Diff the live listing against the (already refreshed) source snapshot.

    Pass ``trading`` to check the buyer-facing page rather than the inventory
    record (see ``_fetch_live_content``)."""
    row = conn.execute(
        "SELECT title, description, attributes, specs, listing_id, optimization "
        "FROM collected_products WHERE sku = ?",
        (sku,),
    ).fetchone()
    if row is None:
        return [{"type": "sku_not_in_db", "severity": "HIGH", "detail": f"{sku} not in collected_products"}]
    source_title, source_description, attributes_json, specs_json, listing_id, optimization_json = row
    attributes = json.loads(attributes_json or "{}")
    specs = json.loads(specs_json or "{}")

    live = _fetch_live_content(ebay_client, sku, listing_id, trading=trading)
    if live is None:
        return [{"type": "live_fetch_failed", "severity": "HIGH", "detail": "cannot read live listing content"}]

    issues: list[dict] = []

    constraints = build_source_constraints(
        attrs=attributes,
        specs=specs,
        source_description=source_description or "",
        source_title=source_title or "",
    )
    for violation in detect_claim_violations(
        source_constraints=constraints,
        generated_title=live["title"],
        generated_description=live["description"],
        generated_aspects=live["aspects"],
    ):
        if violation.severity in ("CRITICAL", "HIGH"):
            issues.append(
                {
                    "type": f"claim_{violation.claim_type}",
                    "severity": violation.severity,
                    "detail": f"{violation.claim_text} in {violation.location} (source={violation.source_evidence})",
                }
            )

    for issue in find_source_spec_consistency_issues(
        description=live["description"],
        aspects=live["aspects"],
        source_title=source_title or "",
        source_description=source_description or "",
        attributes=attributes,
    ):
        issues.append(
            {
                "type": issue.code,
                "severity": "CRITICAL" if issue.severity == "BLOCKER" else "HIGH",
                "detail": issue.message,
            }
        )

    qc_profile = resolve_qc_profile()
    if qc_profile == "furniture":
        box_dims_detail = _source_dims_are_box_dims(attributes, specs, f"{source_title or ''} {live['title']}")
        if box_dims_detail:
            issues.append({"type": "suspect_source_dimensions", "severity": "HIGH", "detail": box_dims_detail})
        for aspect_key, attr_key, tolerance in _MEASUREMENT_CHECKS:
            if box_dims_detail and aspect_key != "Item Weight":
                continue
            live_value = _first_float(_aspect_first(live["aspects"], aspect_key))
            source_value = _first_float(attributes.get(attr_key))
            if live_value is not None and source_value is not None and abs(live_value - source_value) > tolerance:
                issues.append(
                    {
                        "type": "measurement_drift",
                        "severity": "CRITICAL",
                        "detail": f"{aspect_key}: live={live_value} vs source={source_value} (>{tolerance} tolerance)",
                    }
                )
        depth_check = validate_optional_item_depth_aspect(
            live["aspects"],
            attributes=attributes,
            specs=specs,
            source_title=source_title or "",
            source_description=source_description or "",
        )
        if depth_check:
            depth_error, _ = depth_check
            issues.append(
                {
                    "type": "measurement_drift",
                    "severity": "CRITICAL",
                    "detail": depth_error,
                }
            )
    elif qc_profile == "motors":
        issues.extend(
            _check_fitment_drift(ebay_client, sku, listing_id, optimization_json)
        )

    return issues


def build_clean_html(targets: list[dict]) -> str:
    """Positive confirmation that new orders were checked and matched source."""
    rows = "".join(
        f"<tr><td>{t.get('order_id','')}</td><td>{t.get('sku','')}</td></tr>" for t in targets
    )
    return f"""
    <h2>出单源复核 — 未发现问题</h2>
    <p>本次复核了 <b>{len(targets)}</b> 个新订单，重抓源数据并与 live listing 声明比对，
       未发现 CRITICAL 级不符。</p>
    <table border="1" cellpadding="6" style="border-collapse:collapse;">
      <tr><th>订单号</th><th>SKU</th></tr>{rows}
    </table>
    <p style="color:#999;font-size:12px;">来自 scripts/order_source_recheck.py —
       这封"无问题"回执是刻意发送的：没有邮件应当只意味着没有新订单，
       而不是复核跑失败了。</p>
    """


def build_alert_html(alerts: list[dict]) -> str:
    blocks = []
    for alert in alerts:
        rows = "".join(
            f"<tr><td>{i['severity']}</td><td>{i['type']}</td><td>{i['detail']}</td></tr>"
            for i in alert["issues"]
        )
        blocks.append(
            f"<h3>订单 {alert['order_id']} — SKU {alert['sku']}</h3>"
            f"<table border='1' cellpadding='6' style='border-collapse:collapse;'>"
            f"<tr><th>级别</th><th>类型</th><th>详情</th></tr>{rows}</table>"
        )
    return (
        "<h2>出单源复核告警</h2>"
        "<p>以下订单的 listing 声明与供应商当前源数据不符，请在发货前处理（联系买家或修正 listing），避免售后退款。</p>"
        + "".join(blocks)
        + "<p style=\"color:#999;font-size:12px;\">来自 scripts/order_source_recheck.py</p>"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours-back", type=float, default=26.0, help="order lookback window")
    parser.add_argument("--sku", action="append", help="skip GetOrders and check this SKU directly")
    parser.add_argument("--dry-run", action="store_true", help="no DB writes, no email")
    parser.add_argument("--email", action="store_true", help="email critical mismatches")
    args = parser.parse_args()

    from src.clients.real_ebay_client import create_real_ebay_client

    ebay = create_real_ebay_client(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))
    dajian = None
    client_id, client_secret = os.getenv("DAJIAN_API_KEY"), os.getenv("DAJIAN_API_SECRET")
    if client_id and client_secret:
        from src.clients.dajian_client import DaJianClient

        dajian = DaJianClient(client_id, client_secret)

    conn = sqlite3.connect(DB_PATH)
    ensure_recheck_table(conn)

    if args.sku:
        targets = [{"order_id": f"manual-{datetime.now():%Y%m%d%H%M%S}", "sku": sku} for sku in args.sku]
    else:
        trading = _make_trading_client()
        # A single 30s read timeout used to fail the whole run with exit 1 and
        # raise a ❌ that looked like a real defect (2026-07-22 08:22). The task
        # runs every 6h over an 8h window, so coverage self-heals — but the
        # alarm did not, and real failures drown in that noise. Retry the flake.
        orders = None
        for attempt in range(3):
            try:
                orders = fetch_recent_orders(trading, args.hours_back)
                break
            except Exception as exc:
                if attempt == 2:
                    print(f"[ERROR] GetOrders failed after 3 attempts: {exc}")
                    return 1
                delay = 5 * (attempt + 1)
                print(f"[WARN] GetOrders attempt {attempt + 1}/3 failed ({exc}); retrying in {delay}s")
                time.sleep(delay)
        print(f"Orders in the last {args.hours_back:g}h: {len(orders)} line item(s)")
        targets = [o for o in orders if not already_checked(conn, o["order_id"], o["sku"])]
        print(f"New (unchecked) line items: {len(targets)}")

    # The recheck compares what the buyer sees: the listing page, not the
    # inventory record.  Inventory stays the fallback if Trading is down.
    try:
        page_trading = _make_trading_client()
    except Exception as exc:
        print(f"[WARN] Trading client unavailable ({exc}); checking inventory records instead of buyer pages")
        page_trading = None

    alerts: list[dict] = []
    for target in targets:
        sku = target["sku"]
        order_id = target["order_id"]

        if dajian is not None and not args.dry_run:
            refresh_skus(conn, dajian, [sku], apply=True, context=f"order_recheck:{order_id}")

        issues = check_sku_against_fresh_source(conn, ebay, sku, trading=page_trading)
        critical = [i for i in issues if i["severity"] == "CRITICAL"]
        status = "CRITICAL" if critical else ("issues" if issues else "clean")
        print(f"  {order_id} / {sku}: {status}" + (f" — {len(issues)} issue(s)" if issues else ""))
        for issue in issues:
            print(f"      [{issue['severity']}] {issue['type']}: {issue['detail']}")

        if critical:
            alerts.append({"order_id": order_id, "sku": sku, "issues": issues})

        if not args.dry_run:
            conn.execute(
                "INSERT OR IGNORE INTO order_recheck_log (order_id, sku, issues_json, alerted) VALUES (?, ?, ?, ?)",
                (order_id, sku, json.dumps(issues, ensure_ascii=False), 1 if critical else 0),
            )
            conn.commit()

    # 2026-10 email simplification: clean rechecks stay local / digest-only.
    # SMTP only when a CRITICAL mismatch needs immediate attention. Task failure
    # still alerts via scheduler_daemon._notify_failure.
    # D-dec2 default: silence clean runs (parity with GP/Aqua live).
    if targets and args.email and not args.dry_run:
        from src.utils.email_sender import send_email
        from src.utils.email_policy import should_smtp

        if alerts:
            send_email(
                _branded_email_subject(f"⚠ 出单源复核: {len(alerts)} 个订单的 listing 与源不符"),
                build_alert_html(alerts),
                send_smtp=should_smtp(has_issues=True),
            )
        else:
            # Local archive only (no inbox noise).
            send_email(
                _branded_email_subject(
                    f"✅ 出单源复核: {len(targets)} 个新订单已复核，未发现与源不符"
                ),
                build_clean_html(targets),
                send_smtp=should_smtp(has_issues=False),
            )
            print(f"clean recheck archived locally ({len(targets)} order(s); SMTP silenced)")
    elif alerts:
        print(f"{len(alerts)} critical alert(s) (email suppressed: use --email without --dry-run)")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
