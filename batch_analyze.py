#!/usr/bin/env python3
"""批量分析所有 COLLECTED 状态的产品"""
import atexit
import os
import sys
sys.path.insert(0, '.')
from datetime import UTC, datetime

from dotenv import load_dotenv
load_dotenv()

from src.db.collection_db import SessionLocal
from src.db.collection_models import CollectedProduct, CorruptLogs
from src.services.ebay_category_matcher import create_category_matcher
from src.services.pricing_engine import PricingEngine
from sqlalchemy.orm.attributes import flag_modified
from qwen_optimizer import QwenOptimizer, optimize_product_full_with_timeout
from src.utils.copy_skip_gate import (
    apply_copy_skip,
    apply_live_supplier_quote,
    cargo_gate_applies,
    evaluate_copy_skip,
    lookup_live_supplier_quote,
    market_advisory_log_line,
    market_median_from_intel,
)
from src.utils.listing_quality_gate import (
    blocking_issue_messages,
    find_pre_llm_assembly_conflict,
    normalize_generated_listing,
    validate_listing_quality,
)

# 初始化
db = SessionLocal()
QWEN_KEY = os.getenv("QWEN_API_KEY")
CATEGORY_MATCHER = create_category_matcher(os.getenv("EBAY_ENVIRONMENT", "PRODUCTION"))


def _utcnow_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)

def _acquire_analyze_lock(wait_secs: int = 300):
    """Best-effort PID/mtime file lock preventing concurrent batch_analyze SQLite races."""
    import time
    from pathlib import Path

    lock_path = Path(__file__).resolve().parent / "logs" / "_batch_analyze.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + wait_secs
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii"))
            os.close(fd)
            return lock_path
        except FileExistsError:
            stale = False
            try:
                raw_pid = lock_path.read_text(encoding="utf-8").strip()
                age = time.time() - lock_path.stat().st_mtime
                pid_int = int(raw_pid) if raw_pid.isdigit() else 0
                if age > 7200:
                    stale = True
                elif pid_int > 0 and sys.platform == "win32":
                    import ctypes
                    handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid_int)
                    if not handle:
                        stale = True
                    else:
                        ctypes.windll.kernel32.CloseHandle(handle)
            except Exception:
                stale = False
            if stale:
                try:
                    lock_path.unlink(missing_ok=True)
                    continue
                except Exception:
                    pass
            if time.time() >= deadline:
                print("⚠️ batch_analyze lock timeout, proceeding safely...")
                return None
            time.sleep(5)


def _release_analyze_lock(lock_path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except Exception:
        pass


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="批量分析 COLLECTED 状态产品")
    parser.add_argument("--limit", type=int, default=0, help="最多分析条数 (0=全部)")
    parser.add_argument("--sku-list", type=str, default="", help="指定逗号分隔 SKU")
    args, _ = parser.parse_known_args(argv)

    if not QWEN_KEY:
        print("❌ QWEN_API_KEY 未设置")
        sys.exit(1)

    lock_path = _acquire_analyze_lock()
    if lock_path is not None:
        # Released at interpreter exit (normal return, sys.exit or exception);
        # a hard kill leaves a stale lock that _acquire_analyze_lock reaps.
        atexit.register(_release_analyze_lock, lock_path)

    qwen = QwenOptimizer(api_key=QWEN_KEY)

    # 获取 COLLECTED 状态的产品（先只取 id/sku，避免一行损坏拖垮整批）
    query = db.query(CollectedProduct.id, CollectedProduct.sku).filter_by(status='COLLECTED')
    if args.sku_list:
        wanted = [s.strip() for s in args.sku_list.split(",") if s.strip()]
        if wanted:
            query = query.filter(CollectedProduct.sku.in_(wanted))
    if args.limit and args.limit > 0:
        query = query.limit(args.limit)
    candidates = query.all()

    if not candidates:
        print("✅ 没有需要处理的 COLLECTED 状态产品")
        sys.exit(0)

    print(f"📦 发现 {len(candidates)} 个待处理产品\n")

    success = 0
    failed = 0

    for i, candidate in enumerate(candidates, 1):
        product_id, sku = candidate[0], candidate[1]
        product = None
        print(f"[{i}/{len(candidates)}] 处理 {sku}...")
        
        try:
            product = (
                db.query(CollectedProduct)
                .filter(CollectedProduct.id == product_id)
                .one()
            )
            if isinstance(product.logs, CorruptLogs):
                print(f"  ⏭ corrupt_logs:{product.logs.parse_status} (no write)\n")
                continue
            # 1. 计算价格
            specs = product.specs or {}
            attributes = product.attributes or {}
            is_oversize = 'Dimensions' in specs or 'Dimensions' in attributes
            
            live_applied = apply_live_supplier_quote(product, lookup_live_supplier_quote(product.sku))
            apply_cargo = cargo_gate_applies(specs, live_quote_applied=live_applied)
            if live_applied:
                from sqlalchemy.orm.attributes import flag_modified
                flag_modified(product, "specs")
                print(f"  💲 Live supplier quote: price=${product.price} ship=${product.shipping}")

            dajian_costs = PricingEngine.calculate_dajian_cost(
                product_price=product.price,
                shipping_cost=product.shipping,
                is_oversize=is_oversize
            )
            
            safe_price = PricingEngine.calculate_selling_price(dajian_costs["total_dajian_cost"], 0.15)

            local_skip = evaluate_copy_skip(
                sku=product.sku,
                product_price=product.price,
                shipping=product.shipping,
                is_oversize=is_oversize,
                attributes=attributes,
                specs=specs,
                description=product.description or "",
                title=product.title or "",
                include_market=False,
                dims_mode="require",
                apply_cargo=apply_cargo,
                currency=getattr(product, "supplier_currency", None),
            )
            if local_skip.skip:
                apply_copy_skip(product, local_skip, cost_breakdown=dajian_costs)
                flag_modified(product, "logs")
                flag_modified(product, "cost_breakdown")
                db.commit()
                print(f"  ⏭ copy_skip {','.join(local_skip.reasons)} (no LLM)\n")
                continue

            pre_conflict = find_pre_llm_assembly_conflict(
                source_title=product.title or "",
                source_description=product.description or "",
                attributes=attributes,
                specs=specs,
            )
            if pre_conflict:
                raise ValueError(f"Pre-LLM quality gate failed: {pre_conflict}")

            market_intel = None
            try:
                market_intel = qwen.fetch_market_intelligence(product.title)
            except Exception as mi_err:
                print(f"  ⚠️ Market intel failed: {mi_err}")
            market_skip = evaluate_copy_skip(
                sku=product.sku,
                product_price=product.price,
                shipping=product.shipping,
                is_oversize=is_oversize,
                attributes=attributes,
                specs=specs,
                description=product.description or "",
                title=product.title or "",
                market_median=market_median_from_intel(market_intel),
                include_market=True,
                dims_mode="require",
                apply_cargo=apply_cargo,
                currency=getattr(product, "supplier_currency", None),
            )
            advisory_line = market_advisory_log_line(market_skip.detail)
            if advisory_line:
                print(f"  {advisory_line}")
            if market_skip.skip:
                apply_copy_skip(product, market_skip, cost_breakdown=dajian_costs)
                flag_modified(product, "logs")
                flag_modified(product, "cost_breakdown")
                db.commit()
                print(f"  ⏭ copy_skip {','.join(market_skip.reasons)} (no LLM)\n")
                continue

            # 2. AI 优化 — survivors that can still near-or-SAFE publish
            opt_data = None
            previous_errors = []
            for attempt in range(2):
                try:
                    opt_data = optimize_product_full_with_timeout(
                        api_key=QWEN_KEY,
                        original_title=product.title,
                        original_description=product.description or '',
                        attributes=attributes,
                        specs=specs,
                        images=product.images or [],
                        market_intel=market_intel,
                        previous_errors=previous_errors if previous_errors else None
                    )
                    opt_data = normalize_generated_listing(
                        opt_data,
                        source_title=product.title,
                        source_description=product.description or '',
                        attributes=attributes,
                        specs=specs,
                        images=product.images or [],
                        videos=product.videos or [],
                        category_matcher=CATEGORY_MATCHER,
                    )
                    quality_issues = validate_listing_quality(
                        opt_data,
                        source_title=product.title,
                        source_description=product.description or '',
                        attributes=attributes,
                        specs=specs,
                        images=product.images or [],
                        videos=product.videos or [],
                        category_matcher=CATEGORY_MATCHER,
                    )
                    blockers = blocking_issue_messages(quality_issues)
                    if blockers:
                        raise ValueError("Listing quality gate failed: " + "; ".join(blockers[:8]))
                    break # Success!
                except ValueError as ve:
                    if attempt < 1 and "quality gate failed" in str(ve):
                        print(f"  [Attempt {attempt+1}/2] ❌ {ve}. Retrying...")
                        err_str = str(ve).replace("Listing quality gate failed: ", "")
                        previous_errors = err_str.split("; ")
                    else:
                        raise # Give up after 2 tries or if it's not a quality gate issue
            
            # 3. 保存
            product.optimization = opt_data
            product.cost_breakdown = dajian_costs
            product.suggested_price = safe_price['selling_price']
            product.status = "READY"
            
            flag_modified(product, 'optimization')
            flag_modified(product, 'cost_breakdown')
            
            db.commit()
            print(f"  ✅ 完成\n")
            success += 1
            
        except Exception as e:
            print(f"  ❌ 失败: {e}\n")
            db.rollback()
            if product is None:
                continue
            failed += 1
            product = db.merge(product)
            product.status = "ERROR"
            product.logs = (product.logs or []) + [
                f"Batch analysis error at {_utcnow_naive().isoformat()}: {e}"
            ]
            flag_modified(product, 'logs')
            db.commit()

    db.close()

    print(f"\n{'='*50}")
    print(f"📊 处理完成: 成功 {success}, 失败 {failed}")

if __name__ == '__main__':
    from multiprocessing import freeze_support
    freeze_support()
    main()
