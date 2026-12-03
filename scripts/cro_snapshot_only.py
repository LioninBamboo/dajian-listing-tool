"""Daily CRO traffic snapshot, diagnose only.

Runs the funnel diagnosis and writes today's rows to ``cro_snapshots`` plus
``reports/cro_daily_<date>.json``. Nothing is enqueued (``enqueue_p1=False``),
so no listing is changed. Sub-stores use this instead of the full CRO
execution chain.

    python scripts/cro_snapshot_only.py
"""
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from daily_tasks import run_cro_diagnose  # noqa: E402


def main() -> int:
    rep = run_cro_diagnose(enqueue_p1=False)
    summary = (rep or {}).get('summary') or {}
    print(json.dumps({
        'status': rep.get('status', 'ok') if isinstance(rep, dict) else 'unknown',
        'error': rep.get('error') if isinstance(rep, dict) else None,
        'snapshots_saved': rep.get('snapshots_saved') if isinstance(rep, dict) else None,
        'total': summary.get('total'),
        'by_funnel_stage': summary.get('by_funnel_stage'),
    }, ensure_ascii=False))
    if not isinstance(rep, dict) or rep.get('error'):
        return 1
    if rep.get('status') == 'degraded_skipped':
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
