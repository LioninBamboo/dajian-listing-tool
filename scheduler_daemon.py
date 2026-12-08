#!/usr/bin/env python3
"""
Dajian Listing Tool — 后台调度守护进程

解决的问题:
1. Windows 计划任务 "Interactive Only" → 锁屏就不执行
2. start.bat 每次运行只执行一次 → 无持续调度
3. cmd /k + pause → 窗口堆积不关闭
4. 可在流量高峰前后自动运行关键审计任务

架构:
- 单个 Python 进程 (无窗口, 无 GUI 依赖)
- PID 锁文件防重复启动
- schedule 库内置 cron 调度
- 每个任务独立 subprocess 执行, 超时自动杀死
- 健康状态文件 → Dashboard 可读
- 异常邮件通知

时间表 (可修改):
  09:15  财务同步 (finance_sync_orders)
  09:18  GIGA 推单 (默认 dry-run，显式开关后 apply)
  09:22  GIGA→eBay 运单回写 (默认 dry-run，显式开关后 apply)
  09:30  每日全量任务 (daily_tasks.py，含库存同步+财务再刷+日报)
  11:30  eBay/GIGA live listing 内容审计
  每4h   履约闭环 (push + sync + finance_sync)
  每2h   自动分析 (daily_tasks.py --analyze-only)

使用:
  python scheduler_daemon.py          # 前台运行 (调试)
  pythonw scheduler_daemon.py         # 无窗口后台运行 (推荐)
  python scheduler_daemon.py --once   # 立即执行全部任务一次后退出
"""
import os
import sys
import io
import json
import time
import signal
import logging
import subprocess
import argparse
import atexit
import uuid
from pathlib import Path
from datetime import datetime, timedelta

# Ensure UTF-8 output on Chinese Windows
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if not _stream:
        continue
    try:
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
        elif hasattr(_stream, "buffer"):
            setattr(
                sys,
                _stream_name,
                io.TextIOWrapper(_stream.buffer, encoding="utf-8", errors="replace", line_buffering=True),
            )
    except Exception:
        pass

import schedule

from src.db.database_safety import validate_runtime_database
from src.utils.process_identity import (
    get_process_creation_marker,
    is_process_identity_alive,
)
from src.utils.store_profile import get_store_profile

# ─── 配置 ───────────────────────────────────────────────
PROJECT_ROOT = Path(__file__).parent
PYTHON_EXE = str(PROJECT_ROOT / '.venv' / 'Scripts' / 'python.exe')
PID_FILE = PROJECT_ROOT / 'logs' / '_scheduler.pid'
HEALTH_FILE = PROJECT_ROOT / 'logs' / '_scheduler_health.json'
MAINTENANCE_FILE = PROJECT_ROOT / 'logs' / '_maintenance.lock'
LOG_DIR = PROJECT_ROOT / 'logs'
TASK_LOCK_DIR = LOG_DIR / '_task_locks'
TASK_WORKER = PROJECT_ROOT / 'src' / 'utils' / 'task_worker.py'
LOG_DIR.mkdir(exist_ok=True)

# 任务超时 (秒)
TASK_TIMEOUT = {
    'title_optimize': 7200,    # 2小时
    'listing_audit': 10800,    # 3小时 (全量 live eBay/GIGA 内容审计)
    'source_aspect_autofix': 7200,   # 2小时 (定向写回,逐 SKU live 调用)
    'missing_video_autofix': 7200,   # 2小时 (限量视频上传/挂接)
    'daily_tasks': 14400,      # 4小时 (周一/周四全库调价常超过 3h)
    # 子店: 库存同步 + 幽灵缺货恢复. 数量对齐(5b25466)每笔写入约 13s;
    # 2026-12-07 GrovePop 首日 ~270 笔在 1800s 被杀, 只完成 143 笔。
    'ops_daily': 5400,         # 90分钟
    'auto_analyze': 3600,      # 1小时
    'smart_reprice': 7200,     # 2小时
    'ad_restore': 3600,        # 1小时
    'smart_bid': 3600,         # 1小时
    'bid_rollback': 3600,      # 1小时
    'blacklist_cleanup': 1800, # 30分钟
    'guard_anomaly': 600,      # 10分钟
    'ads_enroll': 3600,        # 1小时 (子店安全开广告)
    'health_check': 3600,      # 1小时
    'cro_consume': 5400,
    'cro_image_refresh': 1800,
    'cro_fill_specifics': 1800,       # 90分钟 (CRO 队列消费 + 改价)
    'cro_promote': 1800,
    'cro_send_offer': 900,
    'cro_title_rewrite': 900,
    'cro_ops_snapshot': 1800,
    'cro_lifecycle_detect': 900,
    'cro_lifecycle_evaluate': 900,
    'mi_snapshot': 3600,       # 1小时 (F17 机会发现, 并发查 eBay Browse)
    'listing_status_sync': 1800,  # 30分钟 (ActiveList 全量分页 + 死链协调)
    'auto_publish': 3600,      # 1小时 (READY 草稿刊登; 默认 dry-run)
    'source_refresh': 1800,    # 30分钟 (全量 PUBLISHED 源快照刷新, 批量 detailInfo)
    'order_recheck': 900,      # 15分钟 (出单源复核: GetOrders + 单 SKU 源重抓比对)
    'semantic_rewrite': 7200,  # 2小时 (语义改写管线: 日审增量队列, 默认限 80)
    'finance_sync': 900,       # 15分钟 (eBay 订单 → 财务 PnL 本地表)
    'giga_dropship_push': 1800,  # 30分钟 (PAID 未履约 → GIGA 推单)
    'giga_dropship_sync': 1800,  # 30分钟 (GIGA 运单 → eBay 标发)
}

# Windows execution-state flags. Do not use ES_DISPLAY_REQUIRED: the scheduler
# should keep background tasks alive without keeping the screen visible.
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

# ─── 日志 ─────────────────────────────────────────────────
log_file = LOG_DIR / 'scheduler_daemon.log'
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(log_file, encoding='utf-8', mode='a'),
        logging.StreamHandler(),
    ]
)
logger = logging.getLogger('scheduler')

# ─── PID 锁 ──────────────────────────────────────────────

_mutex_handle = None  # 保持 mutex 生命周期
IS_DAEMON_PROCESS = False


def _windows_awake_flags(enable: bool) -> int:
    """Build SetThreadExecutionState flags for background scheduler work."""
    flags = ES_CONTINUOUS
    if enable:
        flags |= ES_SYSTEM_REQUIRED
    return flags


def request_system_awake(enable: bool = True, set_thread_execution_state=None) -> bool:
    """Prevent Windows idle sleep while still allowing the display to turn off."""
    if sys.platform != 'win32':
        return False

    try:
        if set_thread_execution_state is None:
            import ctypes
            set_thread_execution_state = ctypes.windll.kernel32.SetThreadExecutionState

        result = set_thread_execution_state(_windows_awake_flags(enable))
        if result == 0:
            action = "设置" if enable else "释放"
            logger.warning(f"{action} Windows 保持唤醒状态失败 (SetThreadExecutionState returned 0)")
            return False

        if enable:
            logger.info("已请求 Windows 保持系统运行（允许屏幕关闭）")
        else:
            logger.info("已释放 Windows 保持系统运行请求")
        return True
    except Exception as e:
        action = "设置" if enable else "释放"
        logger.warning(f"{action} Windows 保持唤醒状态异常: {e}")
        return False


def ensure_pid_file() -> None:
    """确保 PID 文件存在且与当前进程一致。"""
    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        current_pid = str(os.getpid())
        existing_pid = PID_FILE.read_text().strip() if PID_FILE.exists() else ""
        if existing_pid != current_pid:
            PID_FILE.write_text(current_pid, encoding='utf-8')
    except Exception as e:
        logger.warning(f"无法写入 PID 文件: {e}")

def acquire_lock():
    """获取 PID 锁, 防止守护进程重复启动 (Windows Named Mutex)"""
    global _mutex_handle
    import ctypes
    kernel32 = ctypes.windll.kernel32

    # 使用 Windows Named Mutex — 内核级互斥，彻底防止竞争
    MUTEX_NAME = get_store_profile().resolved_scheduler_mutex_name()
    ERROR_ALREADY_EXISTS = 183

    _mutex_handle = kernel32.CreateMutexW(None, True, MUTEX_NAME)
    last_err = kernel32.GetLastError()

    if last_err == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(_mutex_handle)
        _mutex_handle = None
        # Another instance already holds the mutex — treat as success for Task
        # Scheduler / duplicate 08:50 starts (already running = healthy).
        logger.error("调度器已在运行 (另一个实例持有 mutex), 退出")
        sys.exit(0)

    if not _mutex_handle:
        logger.error(f"无法创建 mutex (error={last_err}), 退出")
        sys.exit(1)

    # 同时写入 PID 文件 (用于监控/日志)
    ensure_pid_file()
    atexit.register(release_lock)
    logger.info(
        f"PID 锁已获取: {os.getpid()} "
        f"(mutex={get_store_profile().resolved_scheduler_mutex_name()})"
    )


def _scheduler_profile_name() -> str:
    try:
        return str(getattr(get_store_profile(), 'scheduler_profile', 'full') or 'full').strip().lower()
    except Exception:
        return ''


def _is_ops_scheduler() -> bool:
    """Trust a successfully loaded profile; peek YAML only when load fails.

    A leftover GrovePop ``scheduler_profile: ops`` in STORE_PROFILE_PATH /
    store_profile.local.yaml must not shrink a Main full/daily cadence that
    already loaded cleanly.
    """
    try:
        profile = get_store_profile()
    except Exception:
        from src.utils.store_profile import peek_yaml_says_ops
        return peek_yaml_says_ops()
    return bool(getattr(profile, 'is_ops_scheduler', False))


def _ops_qc_autofix_enabled() -> bool:
    try:
        return bool(get_store_profile().ops_qc_autofix_enabled)
    except Exception:
        return False


def _ops_ads_enabled() -> bool:
    try:
        return bool(get_store_profile().ops_ads_enabled)
    except Exception:
        return False


def _cro_promote_scheduler_enabled() -> bool:
    """Fail-closed: missing/unreadable profile => do not auto-raise ad bids."""
    try:
        return bool(get_store_profile().cro_promote_scheduler_enabled)
    except Exception:
        return False


def _ops_daily_time() -> str:
    """Resolve HH:MM for ops_daily (allows staggering sub-stores ahead of 09:30)."""
    try:
        return str(get_store_profile().resolved_ops_daily_time)
    except Exception:
        return "09:30"


def _worker_creation_flags() -> int:
    """Hide console windows and run child workers at BelowNormal CPU priority on Win32."""
    if sys.platform != 'win32':
        return 0
    return (
        getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        | getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0)
    )


# Health status ``skipped`` on these jobs still counts as done for the day.
_GATE_SKIP_DONE_TODAY = frozenset({
    'cro_promote',
    'ad_restore',
    'ads_enroll',
})

MAIN_AD_CREATE_SKIP_MESSAGE = (
    'Skipped (Main AquaVerve: scheduler_enable_cro_promote off)'
)


def _main_scheduled_ad_create_blocked() -> bool:
    """Main AquaVerve only. Unreadable profile fails closed (default is Main).

    Substores (any brand other than AquaVerve) keep the pre-PR ad path.
    """
    try:
        return bool(get_store_profile().scheduled_ad_create_blocked)
    except Exception:
        return True


def _main_scheduled_ad_restore_blocked() -> bool:
    """Main-only gate for ad_restore (base-rate enroll, no bid raises).

    Unblocked by ``scheduler_enable_ad_restore`` or the promote flag.
    Unreadable profile fails closed like ``_main_scheduled_ad_create_blocked``.
    """
    try:
        return bool(get_store_profile().scheduled_ad_restore_blocked)
    except Exception:
        return True


_UNREADABLE_OPS_WARNED = False


def _reset_unreadable_ops_warning() -> None:
    global _UNREADABLE_OPS_WARNED
    _UNREADABLE_OPS_WARNED = False


def _resolved_allowed_jobs():
    """None = unrestricted (Main/full). frozenset = ops fail-closed allowlist."""
    global _UNREADABLE_OPS_WARNED
    from src.utils.store_profile import (
        DEFAULT_OPS_ALLOWED_JOBS,
        peek_yaml_says_ops,
    )
    try:
        profile = get_store_profile()
        return profile.resolved_scheduler_allowed_jobs
    except Exception as exc:
        if peek_yaml_says_ops():
            if not _UNREADABLE_OPS_WARNED:
                logger.warning(
                    "store profile unreadable (%s); fail-closed to ops allowlist %s",
                    exc,
                    list(DEFAULT_OPS_ALLOWED_JOBS),
                )
                _UNREADABLE_OPS_WARNED = True
            return frozenset(DEFAULT_OPS_ALLOWED_JOBS)
        return None


def _job_is_allowed(job_name: str) -> bool:
    allow = _resolved_allowed_jobs()
    if allow is None:
        return True
    return str(job_name or '').strip() in allow


def _log_skip_disallowed(job_name: str, *, via: str) -> None:
    allow = _resolved_allowed_jobs()
    logger.info(
        "skip %s (%s): not on ops allowlist %s",
        job_name,
        via,
        sorted(allow) if allow is not None else [],
    )


def release_lock():
    """释放 PID 锁和 mutex"""
    global _mutex_handle
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass
    if _mutex_handle:
        import ctypes
        ctypes.windll.kernel32.ReleaseMutex(_mutex_handle)
        ctypes.windll.kernel32.CloseHandle(_mutex_handle)
        _mutex_handle = None


def _is_pid_alive(pid):
    """检查 PID 是否存活。

    Windows: OpenProcess / tasklist only — never ``os.kill(pid, 0)``.
    POSIX: ``process_identity`` (/proc) with os.kill fallback there only.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False

    if sys.platform == 'win32':
        def _tasklist_pid_alive() -> bool:
            try:
                result = subprocess.run(
                    ['tasklist', '/FI', f'PID eq {pid}', '/NH'],
                    capture_output=True, text=True, timeout=5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                return str(pid) in result.stdout
            except Exception:
                return False

        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return _tasklist_pid_alive()
        except Exception:
            return _tasklist_pid_alive()

    return is_process_identity_alive(pid)


# ─── 健康状态 ─────────────────────────────────────────────

def update_health(task_name, status, message='', duration_sec=0.0):
    """更新健康状态文件 (Dashboard/监控用)"""
    if IS_DAEMON_PROCESS:
        ensure_pid_file()
    try:
        health = {}
        if HEALTH_FILE.exists():
            health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
    except Exception:
        health = {}

    if IS_DAEMON_PROCESS:
        health['daemon_pid'] = os.getpid()
        health['daemon_alive_at'] = datetime.now().isoformat()
    health.setdefault('tasks', {})
    health['tasks'][task_name] = {
        'status': status,       # 'running', 'success', 'failed', 'timeout', 'skipped'
        'message': message[:500],
        'at': datetime.now().isoformat(),
        'duration_sec': round(duration_sec, 1),
    }

    HEALTH_FILE.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding='utf-8')


def _get_task_health(task_name):
    """读取某任务的最新健康状态。"""
    try:
        if not HEALTH_FILE.exists():
            return {}
        health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
        if task_name == 'mi_self_check':
            info = dict(health.get('mi_self_check') or {})
            if info and 'at' not in info:
                info['at'] = info.get('checked_at')
            return info
        return health.get('tasks', {}).get(task_name, {}) or {}
    except Exception:
        return {}


_TASK_STARTED_TODAY_STATUSES = {
    'running',
    'recovering',
    'interrupted',
    'resumed_inventory',
    'success',
    'ok',
    'partial_success',
    'completed_with_errors',
    'timeout',
    'failed',
}

def _newer_qualifying_audit_since(since_iso, now=None):
    """True when a same-day full live_audit appeared after a skipped run."""
    now = now or datetime.now()
    try:
        since_ts = datetime.fromisoformat(str(since_iso)).timestamp()
    except (TypeError, ValueError):
        return False
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from scripts.semantic_rewrite import pick_latest_daily_live_audit
        picked = pick_latest_daily_live_audit(
            list((PROJECT_ROOT / 'logs').glob('listing_audit_fix_*.json')),
            now=now,
        )
    except Exception:
        return False
    if not picked:
        return False
    path, data = picked
    try:
        from scripts.semantic_rewrite import _parse_generated_at
        age_ts = _parse_generated_at(data.get('generated_at'))
        if age_ts is None:
            age_ts = path.stat().st_mtime
    except Exception:
        return False
    return float(age_ts) > since_ts


def _task_succeeded_today(task_name, now=None):
    """判断任务今天是否已经成功执行过（用于防止重复触发）。"""
    now = now or datetime.now()
    info = _get_task_health(task_name)
    if not info:
        return False

    status = str(info.get('status', '')).lower()
    at = info.get('at')
    audit_driven = {
        'source_aspect_autofix',
        'semantic_rewrite',
        'missing_video_autofix',
    }
    done_statuses = {'success', 'ok', 'partial_success', 'completed_with_errors'}
    if status == 'skipped':
        # Visible gate skips still count as done today so recovery does not
        # relaunch a job that already recorded why it did not run.
        if str(task_name) in _GATE_SKIP_DONE_TODAY and at:
            try:
                return datetime.fromisoformat(at).date() == now.date()
            except (TypeError, ValueError):
                return False
        if str(task_name) not in audit_driven or not at:
            return False
        try:
            last_dt = datetime.fromisoformat(at)
        except (TypeError, ValueError):
            return False
        if last_dt.date() != now.date():
            return False
        if _newer_qualifying_audit_since(at, now=now):
            return False
        return True
    if status not in done_statuses or not at:
        return False

    try:
        last_dt = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False

    if last_dt.date() != now.date():
        return False
    return True


def _task_already_started_today(task_name, now=None):
    """True when today's health already recorded a start, including timeout/failed.

    daily_tasks may only open one round per calendar day. Timeout is not success
    (CRO still waits), but it must not trigger another apply.

    Watchdog ``recovering`` without durable partial-run evidence is a late
    first-launch marker only — it must not block the normal full daily path.

    Exception: today's inventory-resume marker means a --sync-only round already
    began (even if health is still ``recovering``) — never open a full apply.
    """
    now = now or datetime.now()
    marker = _read_inventory_resume_marker(task_name, now=now)
    if marker:
        day = str(marker.get('date') or '')
        if not day or day == now.strftime('%Y%m%d'):
            return True
    info = _get_task_health(task_name)
    if not info:
        return False
    status = str(info.get('status', '')).lower()
    at = info.get('at')
    if status not in _TASK_STARTED_TODAY_STATUSES or not at:
        return False
    try:
        last_dt = datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False
    if last_dt.date() != now.date():
        return False
    if status == 'recovering' and not _has_partial_daily_run_evidence_today(task_name, now=now):
        return False
    return True


# Health statuses that may qualify for crash inventory resume (with dead lock).
_RESUME_ELIGIBLE_STATUSES = frozenset({'interrupted', 'recovering', 'running'})
# Explicit terminal outcomes that must never re-enter --sync-only resume.
_RESUME_BLOCKING_STATUSES = frozenset({
    'timeout',
    'failed',
    'success',
    'ok',
    'partial_success',
    'completed_with_errors',
    'resumed_inventory',
})
_RESUME_EXIT75_MAX = 3
_RESUME_EXIT75_BACKOFF_SEC = (30, 120, 300)  # after 1st/2nd/3rd exit-75
# Must match run_task handshake wait; pending older than this is a dead launch.
_RESUME_HANDSHAKE_TIMEOUT_SEC = 15
# Process-local fallback when durable marker I/O fails (same calendar day only).
_RESUME_MARKER_MEMORY: dict[str, dict] = {}
# Monotonic write sequence per day/task (also stamped into marker payloads).
_RESUME_WRITE_SEQ: dict[str, int] = {}


def _inventory_resume_marker_path(task_name='daily_tasks', now=None):
    now = now or datetime.now()
    day = now.strftime('%Y%m%d')
    safe = ''.join(ch if ch.isalnum() or ch in {'-', '_'} else '_' for ch in str(task_name))
    return TASK_LOCK_DIR / f'{safe}.inventory_resume.{day}.json'


def _resume_marker_memory_key(task_name='daily_tasks', now=None):
    now = now or datetime.now()
    # Include TASK_LOCK_DIR so tests / multi-checkout paths do not share state.
    return f"{TASK_LOCK_DIR}:{now.strftime('%Y%m%d')}:{task_name}"


def _resume_write_seq_value(payload) -> int:
    try:
        return int((payload or {}).get('write_seq') or 0)
    except (TypeError, ValueError):
        return 0


def _next_resume_write_seq(task_name='daily_tasks', now=None, *, at_least=0) -> int:
    key = _resume_marker_memory_key(task_name, now=now)
    current = max(int(_RESUME_WRITE_SEQ.get(key) or 0), int(at_least or 0))
    nxt = current + 1
    _RESUME_WRITE_SEQ[key] = nxt
    return nxt


def _stamp_resume_write_seq(task_name, payload, now=None) -> dict:
    data = dict(payload or {})
    data['write_seq'] = _next_resume_write_seq(
        task_name,
        now=now,
        at_least=_resume_write_seq_value(data),
    )
    return data


def _remember_resume_marker(task_name, payload, now=None):
    if not isinstance(payload, dict):
        return
    key = _resume_marker_memory_key(task_name, now=now)
    existing = _RESUME_MARKER_MEMORY.get(key)
    if existing and _resume_write_seq_value(existing) > _resume_write_seq_value(payload):
        return
    _RESUME_MARKER_MEMORY[key] = dict(payload)
    seq = _resume_write_seq_value(payload)
    if seq > int(_RESUME_WRITE_SEQ.get(key) or 0):
        _RESUME_WRITE_SEQ[key] = seq


def _marker_file_within_handshake_window(path, now=None) -> bool:
    """True when marker file mtime is still inside the handshake wait window.

    Uses wall-clock ``time.time()`` (not the injectible ``datetime.now``) so a
    concurrent claimer reading a just-created empty file still sees it as
    in-flight under test clocks that freeze ``datetime.now``.
    """
    del now  # mtime age is wall-clock; kept for call-site symmetry
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age < _RESUME_HANDSHAKE_TIMEOUT_SEC


def _load_resume_marker_from_disk(path):
    """Return parsed dict, or None when missing/empty/unparseable."""
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding='utf-8').strip()
        if not raw:
            return None
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read_inventory_resume_marker(task_name='daily_tasks', now=None):
    """Prefer the newer of durable file vs in-memory fallback (by write_seq)."""
    path = _inventory_resume_marker_path(task_name, now=now)
    disk = _load_resume_marker_from_disk(path)
    mem = _RESUME_MARKER_MEMORY.get(_resume_marker_memory_key(task_name, now=now))
    mem = dict(mem) if isinstance(mem, dict) else None
    if disk and mem:
        if _resume_write_seq_value(mem) > _resume_write_seq_value(disk):
            return mem
        _remember_resume_marker(task_name, disk, now=now)
        return disk
    if disk:
        _remember_resume_marker(task_name, disk, now=now)
        return disk
    if mem:
        return mem
    return None


def _write_inventory_resume_marker(task_name, payload, now=None) -> bool:
    """Atomically rewrite today's resume marker (unique tmp + replace).

    Returns True only when the durable file was successfully replaced.
    On Windows, ``os.replace`` can raise ``PermissionError`` if another handle
    briefly holds the target; retry a few times and never crash the daemon.
    Callers must not treat a False return as success (do not launch resume).
    Always stamps a monotonic ``write_seq`` so memory can beat a stale on-disk
    copy after a failed later write.
    """
    path = _inventory_resume_marker_path(task_name, now=now)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _stamp_resume_write_seq(task_name, payload, now=now)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError as exc:
        logger.warning("inventory resume marker write failed: %s", exc)
        _remember_resume_marker(task_name, payload, now=now)
        return False
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            _remember_resume_marker(task_name, payload, now=now)
            return True
        except PermissionError as exc:
            if attempt >= 4:
                logger.warning(
                    "inventory resume marker replace failed after retries: %s",
                    exc,
                )
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                _remember_resume_marker(task_name, payload, now=now)
                return False
            time.sleep(0.05 * (attempt + 1))
        except OSError as exc:
            logger.warning("inventory resume marker replace failed: %s", exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            _remember_resume_marker(task_name, payload, now=now)
            return False
    _remember_resume_marker(task_name, payload, now=now)
    return False


def _pending_resume_launch_is_stale(marker, now=None):
    """True when a pending marker is older than the handshake wait window."""
    now = now or datetime.now()
    launched = _iso_at_or_none((marker or {}).get('launched_at'))
    if launched is None:
        return True
    return (now - launched).total_seconds() >= _RESUME_HANDSHAKE_TIMEOUT_SEC


def _alert_inventory_resume(message, *, now=None):
    """Surface resume-gate alerts in logs and health for digest/watchdog."""
    text = str(message or '').strip() or 'inventory resume alert'
    logger.warning("[INVENTORY RESUME ALERT] %s", text)
    try:
        update_health(
            '_inventory_resume_alert',
            'alert',
            text[:500],
        )
    except Exception:
        pass


def _resume_launcher_alive(marker):
    """True when the process that wrote the pending resume marker is still alive."""
    if not isinstance(marker, dict):
        return False
    try:
        pid = int(marker.get('launcher_pid') or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    creation = marker.get('launcher_creation_marker') or ''
    if creation:
        return bool(is_process_identity_alive(pid, creation))
    return bool(_is_pid_alive(pid))


def _inventory_resume_already_consumed(task_name='daily_tasks', now=None):
    """True when today's durable resume marker forbids another --sync-only launch.

    Exception: a ``pending`` marker with no handshake/claim (worker never started,
    e.g. reboot right after launch) may allow exactly one more attempt when
    ``never_claimed_retry_used`` is still false and the original launcher is dead.

    Empty/unparseable marker files whose mtime is still inside the handshake
    window are treated as in-flight (consumed) — never as a free retry slot.
    """
    now = now or datetime.now()
    path = _inventory_resume_marker_path(task_name, now=now)
    marker = _read_inventory_resume_marker(task_name, now=now)
    if not marker:
        if path.exists() and _marker_file_within_handshake_window(path, now=now):
            return True
        if path.exists() and not _marker_file_within_handshake_window(path, now=now):
            # Stale unreadable: allow the one never-claimed retry unless gate used.
            gate = path.with_name(path.name + '.never_claimed_retry')
            return gate.exists()
        return False
    day = str(marker.get('date') or '')
    if day and day != now.strftime('%Y%m%d'):
        return False
    outcome = str(marker.get('outcome') or '').lower()
    handshake_claimed = bool(marker.get('handshake_claimed'))
    if outcome == 'exit75':
        retries = int(marker.get('exit75_retries') or 0)
        if retries >= _RESUME_EXIT75_MAX:
            return True
        last = _iso_at_or_none(marker.get('last_exit75_at'))
        if last is None:
            return False
        backoff_idx = min(max(retries - 1, 0), len(_RESUME_EXIT75_BACKOFF_SEC) - 1)
        wait_sec = _RESUME_EXIT75_BACKOFF_SEC[backoff_idx]
        return (now - last).total_seconds() < wait_sec
    if outcome in {'', 'pending'} and not handshake_claimed:
        stale = _pending_resume_launch_is_stale(marker, now=now)
        # Still launching within handshake window: treat as consumed.
        if _resume_launcher_alive(marker) and not stale:
            return True
        # Dead / stale pending (reboot or hung past handshake window): one retry.
        if not marker.get('never_claimed_retry_used'):
            return False
        return True
    # claimed / success / failed / pending-with-handshake — never resume again
    return True


def _emit_claim_write_failed_alert(task_name, now=None, *, detail=''):
    text = (
        f"{task_name}: inventory resume marker initial claim write failed"
        + (f" ({detail})" if detail else '')
        + "; not launching --sync-only"
    )
    return _emit_resume_alert_once(
        task_name,
        _RESUME_ALERT_KIND_CLAIM_WRITE,
        text,
        now=now,
        marker_flag='claim_write_failed_alert_emitted',
    )


def _try_claim_inventory_resume_marker(task_name, launch_token, *, prior_status='', now=None):
    """Atomically claim today's resume slot (O_CREAT|O_EXCL) or take the one never-claimed retry.

    Returns (claimed: bool, marker: dict|None). Only one winner across watchdog/daemon.
    Durable marker write failures return claimed=False (do not launch resume).

    Empty/unparseable marker files inside the handshake window are in-flight:
    do not never-claimed-retry and do not overwrite.
    """
    now = now or datetime.now()
    path = _inventory_resume_marker_path(task_name, now=now)
    path.parent.mkdir(parents=True, exist_ok=True)
    day = now.strftime('%Y%m%d')
    launcher_pid = os.getpid()
    launcher_marker = get_process_creation_marker(launcher_pid) or ''
    fresh = _stamp_resume_write_seq(
        task_name,
        {
            'date': day,
            'launch_token': launch_token,
            'launched_at': now.isoformat(),
            'prior_status': prior_status,
            'outcome': 'pending',
            'handshake_claimed': False,
            'never_claimed_retry_used': False,
            'exit75_retries': 0,
            'launcher_pid': launcher_pid,
            'launcher_creation_marker': launcher_marker,
        },
        now=now,
    )

    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            payload = json.dumps(fresh, ensure_ascii=False, indent=2).encode('utf-8')
            os.write(fd, payload)
            os.fsync(fd)
        except OSError as exc:
            logger.warning("inventory resume marker create write failed: %s", exc)
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            _remember_resume_marker(task_name, fresh, now=now)
            _emit_claim_write_failed_alert(task_name, now=now, detail=str(exc))
            return False, None
        else:
            os.close(fd)
        _remember_resume_marker(task_name, fresh, now=now)
        return True, fresh
    except FileExistsError:
        pass
    except OSError as exc:
        logger.warning("inventory resume marker create failed: %s", exc)
        _emit_claim_write_failed_alert(task_name, now=now, detail=str(exc))
        return False, None

    # File exists: parse carefully — empty/partial create is not a free retry slot.
    disk = _load_resume_marker_from_disk(path)
    if disk is None and path.exists():
        if _marker_file_within_handshake_window(path, now=now):
            # Winner is still writing / fsyncing — treat as in-flight.
            return False, None
        # Stale unreadable: one never-claimed retry may reclaim the slot.
        existing = {
            'date': day,
            'outcome': 'pending',
            'handshake_claimed': False,
            'never_claimed_retry_used': False,
            'exit75_retries': 0,
            'launched_at': None,
        }
    else:
        existing = _read_inventory_resume_marker(task_name, now=now) or disk or {}

    outcome = str(existing.get('outcome') or '').lower()
    handshake_claimed = bool(existing.get('handshake_claimed'))
    stale_pending = _pending_resume_launch_is_stale(existing, now=now)
    launcher_dead = not _resume_launcher_alive(existing) or stale_pending

    # Never-claimed pending (reboot / hung past handshake window): one extra attempt.
    if (
        outcome in {'', 'pending'}
        and not handshake_claimed
        and not existing.get('never_claimed_retry_used')
        and launcher_dead
    ):
        retry_gate = path.with_name(path.name + '.never_claimed_retry')
        try:
            gate_fd = os.open(str(retry_gate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(gate_fd, launch_token.encode('utf-8'))
                os.fsync(gate_fd)
            finally:
                os.close(gate_fd)
        except FileExistsError:
            return False, existing
        except OSError as exc:
            logger.warning("inventory resume never-claimed gate failed: %s", exc)
            return False, existing
        retry_payload = {
            **existing,
            'date': day,
            'launch_token': launch_token,
            'launched_at': now.isoformat(),
            'prior_status': prior_status or existing.get('prior_status'),
            'outcome': 'pending',
            'handshake_claimed': False,
            'never_claimed_retry_used': True,
            'exit75_retries': int(existing.get('exit75_retries') or 0),
            'last_exit75_at': existing.get('last_exit75_at'),
            'launcher_pid': launcher_pid,
            'launcher_creation_marker': launcher_marker,
        }
        if not _write_inventory_resume_marker(task_name, retry_payload, now=now):
            _alert_inventory_resume(
                f"{task_name}: never-claimed retry marker durable write failed; "
                "not launching inventory resume"
            )
            return False, existing
        reason = (
            f"{task_name}: stale pending marker past handshake window "
            f"({_RESUME_HANDSHAKE_TIMEOUT_SEC}s); allowing one extra inventory resume today"
            if stale_pending and _resume_launcher_alive(existing)
            else f"{task_name}: never-claimed pending marker; allowing one extra inventory resume today"
        )
        _alert_inventory_resume(reason)
        return True, retry_payload

    # Exit-75 bounded retry window.
    if outcome == 'exit75' and not _inventory_resume_already_consumed(task_name, now=now):
        retry_payload = {
            **existing,
            'date': day,
            'launch_token': launch_token,
            'launched_at': now.isoformat(),
            'prior_status': prior_status or existing.get('prior_status'),
            'outcome': 'pending',
            'handshake_claimed': False,
            'exit75_retries': int(existing.get('exit75_retries') or 0),
            'last_exit75_at': existing.get('last_exit75_at'),
            'launcher_pid': launcher_pid,
            'launcher_creation_marker': launcher_marker,
            'never_claimed_retry_used': existing.get('never_claimed_retry_used', False),
        }
        if not _write_inventory_resume_marker(task_name, retry_payload, now=now):
            _alert_inventory_resume(
                f"{task_name}: exit75 retry marker durable write failed; "
                "not launching inventory resume"
            )
            return False, existing
        return True, retry_payload

    if _has_partial_daily_run_evidence_today(task_name, now=now):
        _alert_inventory_resume(
            f"{task_name}: inventory resume blocked by today's marker "
            f"(outcome={outcome or 'pending'}, handshake_claimed={handshake_claimed}); "
            "dead-pid lock still present — SKUs may remain unsynced"
        )
    return False, existing


def _mark_resume_handshake_claimed(task_name, launch_token, now=None):
    now = now or datetime.now()
    marker = _read_inventory_resume_marker(task_name, now=now)
    if not marker or marker.get('launch_token') != launch_token:
        return False
    marker['handshake_claimed'] = True
    if str(marker.get('outcome') or '').lower() == 'pending':
        marker['outcome'] = 'claimed'
    return _write_inventory_resume_marker(task_name, marker, now=now)


def _invalidate_lock_as_daemon_kill(task_name, reason='timeout', *, owner_token=None):
    """Mark/remove ONLY this run's lock (matching owner_token).

    Never touch a foreign/live worker lock or a crash lock resume still needs.
    Callers on the unclaimed-handshake path must not invoke this.
    """
    if not owner_token:
        logger.info("↪ skip lock invalidate (%s): missing owner_token", reason)
        return False
    lock_path = _task_lock_path(task_name)
    if not lock_path.exists():
        return False
    try:
        lock_info = json.loads(lock_path.read_text(encoding='utf-8'))
        if not isinstance(lock_info, dict):
            lock_info = {}
    except Exception:
        logger.info("↪ skip lock invalidate (%s): unreadable lock", reason)
        return False
    if lock_info.get('owner_token') != owner_token:
        logger.info(
            "↪ skip lock invalidate (%s): foreign owner_token on %s",
            reason,
            lock_path.name,
        )
        return False
    lock_info['killed_by_daemon'] = True
    lock_info['daemon_kill_reason'] = str(reason)
    lock_info['daemon_kill_at'] = datetime.now().isoformat()
    try:
        tmp = lock_path.with_suffix(lock_path.suffix + '.tmp')
        tmp.write_text(json.dumps(lock_info, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, lock_path)
    except OSError:
        pass
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        logger.info(
            "↪ 任务锁保留但已标记 daemon_kill (%s): %s",
            reason,
            lock_path.name,
        )
    return True


def _today_stale_daily_lock_info(task_name='daily_tasks', now=None):
    """Return today's stale (dead-pid) crash lock payload, else None.

    Durable evidence that daily_tasks actually started today and the worker
    died — independent of watchdog ``recovering`` health writes. Locks the
    daemon itself killed on timeout are excluded.
    """
    now = now or datetime.now()
    lock_path = _task_lock_path(task_name)
    if not lock_path.exists():
        return None
    timeout_sec = int(TASK_TIMEOUT.get(task_name, 3600))
    try:
        lock_info = json.loads(lock_path.read_text(encoding='utf-8'))
        timeout_sec = int(lock_info.get('timeout_sec') or timeout_sec)
    except Exception:
        return None
    if lock_info.get('killed_by_daemon'):
        return None
    started_at = _iso_at_or_none(lock_info.get('started_at'))
    if started_at is None or started_at.date() != now.date():
        return None
    if not _task_lock_is_stale(lock_info, timeout_sec, now=now):
        return None
    return lock_info


def _has_partial_daily_run_evidence_today(task_name='daily_tasks', now=None):
    """True when durable markers show daily_tasks partially ran today."""
    return _today_stale_daily_lock_info(task_name, now=now) is not None


def _should_resume_daily_inventory(task_name='daily_tasks', now=None):
    """True when a mid-run crash left unfinished inventory work today.

    Resume is inventory-sync only (``daily_tasks.py --sync-only`` with
    skip_synced_today). Never a blind full re-apply of live steps.

    Requires ALL of:
    - health status in interrupted/recovering/running (not timeout/failed/success)
    - today's dead-pid lock that was NOT daemon-timeout-killed
    - no durable once-per-day resume marker already consumed (exit-75 / one
      never-claimed retry may still proceed)
    """
    now = now or datetime.now()
    info = _get_task_health(task_name)
    status = str((info or {}).get('status', '')).lower()
    if status in _RESUME_BLOCKING_STATUSES:
        return False
    if status and status not in _RESUME_ELIGIBLE_STATUSES:
        return False
    if _task_run_lock_is_active(task_name, now=now):
        return False
    has_evidence = _has_partial_daily_run_evidence_today(task_name, now=now)
    if _inventory_resume_already_consumed(task_name, now=now):
        if has_evidence:
            _emit_resume_consumed_alert(task_name, now=now)
        return False
    return has_evidence


# Once-per-day alert gates (separate files so backoff cannot steal exhausted).
_RESUME_ALERT_KIND_BLOCKED = 'blocked'
_RESUME_ALERT_KIND_BACKOFF = 'backoff'
_RESUME_ALERT_KIND_EXHAUSTED = 'retries_exhausted'
_RESUME_ALERT_KIND_CLAIM_MISS = 'claim_miss'
_RESUME_ALERT_KIND_CLAIM_WRITE = 'claim_write_failed'


def _emit_resume_alert_once(task_name, kind, message, *, now=None, marker_flag=None):
    """Atomically claim one alert kind for today (O_EXCL gate) and emit it."""
    now = now or datetime.now()
    safe_kind = ''.join(ch if ch.isalnum() or ch in {'-', '_'} else '_' for ch in str(kind))
    path = _inventory_resume_marker_path(task_name, now=now)
    gate = path.with_name(f'{path.name}.{safe_kind}.alert')
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        gate_fd = os.open(str(gate), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            try:
                os.write(gate_fd, str(kind).encode('utf-8'))
                os.fsync(gate_fd)
            except OSError:
                # Exclusive create already owns the once-slot; still emit.
                pass
        finally:
            os.close(gate_fd)
    except FileExistsError:
        return False
    except OSError:
        return False

    if marker_flag:
        marker = _read_inventory_resume_marker(task_name, now=now) or {
            'date': now.strftime('%Y%m%d'),
        }
        if marker.get(marker_flag):
            # Gate won but flag already set (rare); still count as emitted.
            _alert_inventory_resume(message)
            return True
        marker[marker_flag] = True
        try:
            _write_inventory_resume_marker(task_name, marker, now=now)
        except Exception:
            pass
    _alert_inventory_resume(message)
    return True


def _emit_resume_consumed_alert(task_name='daily_tasks', now=None):
    """Choose backoff / exhausted / blocked alert without sharing one gate."""
    now = now or datetime.now()
    marker = _read_inventory_resume_marker(task_name, now=now) or {}
    outcome = str(marker.get('outcome') or '').lower()
    if outcome == 'exit75':
        retries = int(marker.get('exit75_retries') or 0)
        if retries >= _RESUME_EXIT75_MAX:
            return _emit_resume_alert_once(
                task_name,
                _RESUME_ALERT_KIND_EXHAUSTED,
                (
                    f"{task_name}: inventory resume handshake/exit75 retries exhausted "
                    f"({retries}/{_RESUME_EXIT75_MAX}); SKUs may remain unsynced "
                    "— not falling back to full daily apply"
                ),
                now=now,
                marker_flag='exhausted_alert_emitted',
            )
        return _emit_resume_alert_once(
            task_name,
            _RESUME_ALERT_KIND_BACKOFF,
            (
                f"{task_name}: inventory resume waiting exit75 backoff "
                f"(retry {retries}/{_RESUME_EXIT75_MAX}); SKUs may remain unsynced"
            ),
            now=now,
            marker_flag='backoff_alert_emitted',
        )
    return _emit_resume_alert_once(
        task_name,
        _RESUME_ALERT_KIND_BLOCKED,
        (
            f"{task_name}: resume blocked by today's marker while dead-pid "
            f"lock remains (outcome={outcome or 'pending'}); SKUs may remain unsynced"
        ),
        now=now,
        marker_flag='blocked_alert_emitted',
    )


def _emit_blocked_resume_alert_once(task_name='daily_tasks', now=None, *, reason=None):
    """Compat wrapper: emit retries-exhausted or blocked alert (separate gates)."""
    if reason and 'exhaust' in str(reason).lower():
        return _emit_resume_alert_once(
            task_name,
            _RESUME_ALERT_KIND_EXHAUSTED,
            reason,
            now=now,
            marker_flag='exhausted_alert_emitted',
        )
    if reason:
        return _emit_resume_alert_once(
            task_name,
            _RESUME_ALERT_KIND_BLOCKED,
            reason,
            now=now,
            marker_flag='blocked_alert_emitted',
        )
    return _emit_resume_consumed_alert(task_name, now=now)


def _iso_at_or_none(value):
    try:
        if not value:
            return None
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _task_in_progress_or_recovered_today(task_name, scheduled_dt, now=None):
    """Return True when a task is already running or a watchdog recovery was launched today."""
    now = now or datetime.now()
    info = _get_task_health(task_name)
    status = str(info.get('status', '')).lower()
    at_dt = _iso_at_or_none(info.get('at'))
    if (
        status in {'running', 'recovering'}
        and at_dt is not None
        and at_dt.date() == now.date()
        and at_dt >= scheduled_dt
    ):
        return True

    try:
        if not HEALTH_FILE.exists():
            return False
        health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
        recovery = (health.get('watchdog_recovery') or {}).get(task_name) or {}
        recovery_dt = _iso_at_or_none(recovery.get('at'))
        return (
            recovery_dt is not None
            and recovery_dt.date() == now.date()
            and recovery_dt >= scheduled_dt
        )
    except Exception:
        return False


def _task_lock_path(task_name):
    safe_name = ''.join(ch if ch.isalnum() or ch in {'-', '_'} else '_' for ch in str(task_name))
    return TASK_LOCK_DIR / f'{safe_name}.lock'


def _task_lock_is_stale(lock_info, timeout_sec, now=None):
    now = now or datetime.now()
    pid = 0
    try:
        pid = int(lock_info.get('worker_pid') or lock_info.get('pid') or 0)
    except (TypeError, ValueError):
        pid = 0

    started_at = _iso_at_or_none(lock_info.get('started_at'))
    creation_marker = lock_info.get('worker_creation_marker')
    if pid:
        if creation_marker:
            return not is_process_identity_alive(pid, creation_marker)
        return not _is_pid_alive(pid)
    if started_at is None:
        return True

    max_age = timedelta(seconds=max(int(timeout_sec) + 600, 1800))
    if now - started_at > max_age:
        return True
    return False


def _task_run_lock_is_active(task_name, now=None):
    """Return True when a per-task lock still represents a live worker."""
    now = now or datetime.now()
    lock_path = _task_lock_path(task_name)
    if not lock_path.exists():
        return False

    timeout_sec = int(TASK_TIMEOUT.get(task_name, 3600))
    try:
        lock_info = json.loads(lock_path.read_text(encoding='utf-8'))
        timeout_sec = int(lock_info.get('timeout_sec') or timeout_sec)
        return not _task_lock_is_stale(lock_info, timeout_sec, now=now)
    except Exception:
        # The lock is created atomically before its JSON payload is written. A
        # daemon can start in that tiny window, so a recent unreadable lock must
        # fail closed instead of incorrectly interrupting the live task.
        try:
            age_sec = max(0.0, now.timestamp() - lock_path.stat().st_mtime)
        except OSError:
            return False
        max_age_sec = max(timeout_sec + 600, 1800)
        return age_sec <= max_age_sec


def clear_stale_running_tasks():
    """Mark leftover running task states as interrupted after a daemon restart."""
    try:
        if not HEALTH_FILE.exists():
            return
        health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
        tasks = health.get('tasks', {})
        now_iso = datetime.now().isoformat()
        changed = False
        for name, info in tasks.items():
            if name.startswith('_'):
                continue
            if info.get('status') == 'running':
                if _task_run_lock_is_active(name):
                    logger.info(f"保留运行中任务状态: {name} 仍持有有效任务锁")
                    continue
                info['status'] = 'interrupted'
                info['message'] = f"Marked stale after daemon restart at {now_iso}"
                info['at'] = now_iso
                info['duration_sec'] = 0.0
                changed = True
        if changed:
            HEALTH_FILE.write_text(json.dumps(health, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception as e:
        logger.warning(f"清理陈旧任务状态失败: {e}")


# ─── 任务执行器 ──────────────────────────────────────────

def run_task(
    task_name,
    cmd_args,
    timeout_sec=3600,
    on_worker_claimed=None,
    *,
    preserve_health_on_handshake_miss=False,
):
    """
    在子进程中执行任务

    - 完全独立进程 (不占用守护进程的内存/状态)
    - 超时自动杀死
    - 返回 (success, message)
    - on_worker_claimed: optional callback after this run's worker claims the lock
    - preserve_health_on_handshake_miss: when True (inventory resume), do not
      overwrite health with ``failed`` on handshake timeout / non-75 claim miss
      so the prior crash-eligible status remains for bounded retries
    """
    if not _job_is_allowed(task_name):
        _log_skip_disallowed(task_name, via='run_task')
        return False, f"skipped: not on ops allowlist ({task_name})"
    cmd_str = ' '.join(cmd_args)
    logger.info(f"{'='*50}")
    logger.info(f"▶ 启动任务: {task_name}")
    logger.info(f"  命令: {cmd_str}")
    logger.info(f"  超时: {timeout_sec}s")

    start_time = time.time()
    owner_token = uuid.uuid4().hex
    handshake_path = TASK_LOCK_DIR / f'.{_task_lock_path(task_name).stem}.{owner_token}.handshake.json'
    parent_creation_marker = get_process_creation_marker(os.getpid()) or ''
    full_cmd = [
        PYTHON_EXE,
        str(TASK_WORKER),
        '--task-name', str(task_name),
        '--lock-path', str(_task_lock_path(task_name)),
        '--handshake-path', str(handshake_path),
        '--health-path', str(HEALTH_FILE),
        '--owner-token', owner_token,
        '--timeout-sec', str(int(timeout_sec)),
        '--parent-pid', str(os.getpid()),
        '--parent-creation-marker', parent_creation_marker,
        '--',
        *cmd_args,
    ]

    # 任务级日志文件
    task_log = LOG_DIR / f'_task_{task_name}.log'
    proc = None
    worker_pid = 0

    try:
        with open(task_log, 'w', encoding='utf-8') as f:
            proc = subprocess.Popen(
                full_cmd,
                stdout=f,
                stderr=subprocess.STDOUT,
                cwd=str(PROJECT_ROOT),
                env={**os.environ, 'PYTHONIOENCODING': 'utf-8'},
                creationflags=_worker_creation_flags(),
            )

        # The actual worker atomically owns the lock before it executes target
        # code. This avoids a Windows parent-crash leaving an untracked child.
        handshake = None
        handshake_deadline = time.time() + _RESUME_HANDSHAKE_TIMEOUT_SEC
        while time.time() < handshake_deadline:
            if handshake_path.exists():
                try:
                    handshake = json.loads(handshake_path.read_text(encoding='utf-8'))
                    break
                except Exception:
                    pass
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        if not handshake:
            _terminate_task_worker(proc, proc.pid)
            # Resume path: never invalidate — the worker may already own today's
            # crash lock + partial-run evidence that later --sync-only needs.
            # Non-resume: only invalidate if THIS run's token owns the lock.
            if not preserve_health_on_handshake_miss:
                _invalidate_lock_as_daemon_kill(
                    task_name, reason='handshake_timeout', owner_token=owner_token
                )
            msg = 'Worker lock handshake timed out'
            logger.error(f"❌ 任务启动失败: {task_name}: {msg}")
            if not preserve_health_on_handshake_miss:
                update_health(task_name, 'failed', msg, time.time() - start_time)
            return False, msg

        if not handshake.get('claimed'):
            try:
                returncode = proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _terminate_task_worker(proc, proc.pid)
                # Unclaimed path: another worker holds the lock — NEVER invalidate.
                returncode = proc.returncode
            if returncode == 75:
                logger.info(f"↪ 跳过任务 {task_name}: 已有实际工作进程持有任务锁")
                return True, 'Skipped (already running or recovering)'
            msg = f'Worker lock handshake failed (exit={returncode})'
            logger.error(f"❌ 任务启动失败: {task_name}: {msg}")
            if not preserve_health_on_handshake_miss:
                update_health(task_name, 'failed', msg, time.time() - start_time)
            # Always surface claim-miss (resume + non-resume); resume keeps prior health.
            _emit_resume_alert_once(
                task_name,
                _RESUME_ALERT_KIND_CLAIM_MISS,
                (
                    f"{task_name}: worker lock handshake failed "
                    f"(exit={returncode})"
                    + ('' if preserve_health_on_handshake_miss else '; health marked failed')
                ),
            )
            return False, msg

        worker_pid = int(handshake.get('worker_pid') or proc.pid)
        if on_worker_claimed is not None:
            try:
                on_worker_claimed(owner_token, handshake)
            except Exception as exc:
                logger.warning("on_worker_claimed hook failed: %s", exc)
        update_health(task_name, 'running', f'Started: {cmd_str}')

        # Poll frequently for short tasks while refreshing the daemon heartbeat
        # at the existing 30-second cadence.
        last_heartbeat_at = 0.0
        while True:
            returncode = proc.poll()
            duration = time.time() - start_time

            if returncode is not None:
                break

            if duration >= timeout_sec:
                logger.error(f"⏰ 任务超时 ({timeout_sec}s): {task_name}")
                _terminate_task_worker(proc, worker_pid)
                _invalidate_lock_as_daemon_kill(
                    task_name, reason='timeout', owner_token=owner_token
                )
                update_health(task_name, 'timeout', f'Killed after {timeout_sec}s', duration)
                update_health('_daemon', 'running', f'Timeout while waiting for {task_name}')
                _notify_failure(task_name, f'任务超时 ({timeout_sec}秒), 已强制终止')
                return False, f'Timeout after {timeout_sec}s'

            if duration - last_heartbeat_at >= 30:
                update_health('_daemon', 'running', f'Running {task_name} | elapsed {duration:.0f}s')
                last_heartbeat_at = duration
            time.sleep(1)

        duration = time.time() - start_time

        if returncode == 0:
            logger.info(f"✅ 任务完成: {task_name} ({duration:.0f}s)")
            update_health(task_name, 'success', f'OK in {duration:.0f}s', duration)
            return True, f'Success in {duration:.0f}s'
        if returncode == 2:
            msg = 'Completed with follow-up items; targeted review or retry required'
            logger.warning(f"⚠️ 任务部分完成: {task_name} ({duration:.0f}s)")
            update_health(task_name, 'partial_success', msg, duration)
            return True, msg
        else:
            # 读取最后几行日志
            tail = _tail_file(task_log, 5)
            msg = f'Exit code {returncode}: {tail}'
            logger.error(f"❌ 任务失败: {task_name} (code={returncode}, {duration:.0f}s)")
            logger.error(f"  最后输出: {tail}")
            update_health(task_name, 'failed', msg, duration)
            _notify_failure(task_name, msg)
            return False, msg

    except Exception as e:
        duration = time.time() - start_time
        msg = f'Exception: {e}'
        logger.error(f"❌ 任务异常: {task_name}: {e}")
        if proc is not None and proc.poll() is None:
            _terminate_task_worker(proc, worker_pid or proc.pid)
        update_health(task_name, 'failed', msg, duration)
        _notify_failure(task_name, msg)
        return False, msg
    finally:
        try:
            handshake_path.unlink(missing_ok=True)
        except OSError:
            pass


def _terminate_task_worker(proc, worker_pid):
    """Terminate the actual lock-owning worker, not a venv launcher shim."""
    if sys.platform == 'win32':
        try:
            subprocess.run(
                ['taskkill', '/PID', str(int(worker_pid)), '/F', '/T'],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception as exc:
            logger.warning(f"无法终止实际任务进程 PID {worker_pid}: {exc}")
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
    except Exception:
        pass


def _tail_file(path, n=5):
    """读取文件最后 n 行"""
    try:
        lines = Path(path).read_text(encoding='utf-8', errors='replace').strip().split('\n')
        return '\n'.join(lines[-n:])
    except Exception:
        return '(无法读取日志)'


_FAILURE_MAIL_COOLDOWN_SEC = 3600
_last_failure_mail_at = {}


def _notify_failure(task_name, error_msg):
    """任务失败时发送简短通知邮件

    - pytest 下从不发信 (2026-12-07: 测试在无 .venv 的 worktree 里触发 45 封失败邮件)
    - 同一任务 60 分钟内只发一封, 其余只记日志 (health 照常记录 failed)
    """
    if os.environ.get('PYTEST_CURRENT_TEST'):
        logger.info(f"pytest 运行中, 跳过失败通知邮件: {task_name}")
        return
    now_ts = time.time()
    last_ts = _last_failure_mail_at.get(task_name)
    if last_ts is not None and now_ts - last_ts < _FAILURE_MAIL_COOLDOWN_SEC:
        logger.warning(
            f"失败通知邮件限流: {task_name} 在 {(now_ts - last_ts) / 60:.0f} 分钟前已发过, 本次只记日志"
        )
        return
    _last_failure_mail_at[task_name] = now_ts
    try:
        from src.utils.email_sender import send_email
        now = datetime.now().strftime('%Y-%m-%d %H:%M')
        html = f"""
        <h3 style="color:red;">⚠️ Dajian 任务失败: {task_name}</h3>
        <p>时间: {now}</p>
        <pre style="background:#f5f5f5;padding:10px;">{error_msg[:1000]}</pre>
        <p style="color:#999;font-size:12px;">来自 scheduler_daemon.py</p>
        """
        send_email(f"⚠️ {task_name} 失败 - {now}", html)
    except Exception as e:
        logger.warning(f"失败通知邮件发送失败: {e}")


# ─── 预定任务函数 ─────────────────────────────────────────

def task_title_optimize():
    """标题优化任务已硬停，避免继续向 live listing 写入未经审计的新事实。"""
    message = 'Disabled: title optimization is stopped pending hallucination audit'
    logger.warning("↪ 跳过标题优化: %s", message)
    update_health('title_optimize', 'success', message)
    return True, message


def task_listing_audit():
    """只读 eBay/GIGA live listing 内容审计。"""
    if _task_succeeded_today('listing_audit'):
        logger.info("↪ 跳过刊登内容审计: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    run_task(
        'listing_audit',
        [
            str(PROJECT_ROOT / 'scripts' / 'audit_fix_active_listings.py'),
            '--live',
            '--email',
            '--record-clean-state',
            '--exit-zero-on-issues',
        ],
        timeout_sec=TASK_TIMEOUT['listing_audit'],
    )


# 12:10 自动修白名单。新增类型/key 必须单独决定;categoryId 永远不在其中。
# 单一来源：packages/listing_qc.autofix_whitelist
from listing_qc import (
    MISSING_VIDEO_DAILY_LIMIT_DEFAULT as MISSING_VIDEO_DAILY_LIMIT,
    SCHEDULED_SOURCE_ASPECT_AUTOFIX_FIX_KEYS,
    SCHEDULED_SOURCE_ASPECT_AUTOFIX_ISSUE_TYPES,
    SEMANTIC_REWRITE_DAILY_LIMIT_DEFAULT as SEMANTIC_REWRITE_DAILY_LIMIT,
)

SOURCE_ASPECT_AUTOFIX_ISSUE_TYPES = tuple(SCHEDULED_SOURCE_ASPECT_AUTOFIX_ISSUE_TYPES)
SOURCE_ASPECT_AUTOFIX_FIX_KEYS = tuple(SCHEDULED_SOURCE_ASPECT_AUTOFIX_FIX_KEYS)


def build_source_aspect_autofix_cmd(report_path) -> list[str]:
    """Build the scoped live-fix command for the 12:10 source-aspect job."""
    cmd = [
        str(PROJECT_ROOT / "scripts" / "audit_fix_active_listings.py"),
        "--live",
        "--ignore-clean-freeze",
        "--exit-zero-on-issues",
        "--source-report",
        str(report_path),
    ]
    for issue_type in SOURCE_ASPECT_AUTOFIX_ISSUE_TYPES:
        cmd.extend(["--issue-type", issue_type])
    for fix_key in SOURCE_ASPECT_AUTOFIX_FIX_KEYS:
        cmd.extend(["--fix-key", fix_key])
    cmd.append("--email")
    cmd.append("--fix")
    return cmd


def build_missing_video_autofix_cmd(report_path, *, limit: int = MISSING_VIDEO_DAILY_LIMIT) -> list[str]:
    """Build the capped 13:00 missing-video sync command."""
    return [
        str(PROJECT_ROOT / "scripts" / "audit_fix_active_listings.py"),
        "--live",
        "--ignore-clean-freeze",
        "--exit-zero-on-issues",
        "--source-report",
        str(report_path),
        "--issue-type",
        "missing_video",
        "--fix-key",
        "__sync_video__",
        "--limit",
        str(int(limit)),
        "--email",
        "--fix",
    ]


def _pick_fresh_daily_live_audit_or_skip(task_name: str):
    """Resolve today's live_audit for autofix tasks. Fail closed on stale data."""
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from scripts.semantic_rewrite import pick_latest_daily_live_audit
        picked = pick_latest_daily_live_audit(
            list((PROJECT_ROOT / 'logs').glob('listing_audit_fix_*.json'))
        )
    except Exception as exc:
        logger.warning("SKIP: no fresh daily live_audit (%s)", exc)
        update_health(task_name, 'skipped', f'SKIP: no fresh daily live_audit ({exc})')
        return None
    if not picked:
        try:
            from scripts.semantic_rewrite import last_daily_audit_skip_message
            msg = last_daily_audit_skip_message()
        except Exception:
            msg = "SKIP: no fresh daily live_audit"
        logger.info(msg)
        update_health(task_name, 'skipped', msg)
        return None
    report_path, data = picked
    logger.info(
        "↪ %s using %s generated_at=%s total_published=%s",
        task_name,
        report_path.name,
        data.get("generated_at"),
        data.get("total_published"),
    )
    return report_path, data


def task_source_aspect_autofix():
    """把 GIGA 源参数写回 live 属性 — 严格限定 fix key。

    12:10,在 11:30 审计之后、12:30 语义改写之前。

    为什么单独一个任务而不是给 listing_audit 加 --fix:审计不传 --fix-key 时
    会应用该 SKU 的【全部】待修项,2026-07-27 就是这样把两条室内软包储物凳
    改判进 Outdoor Daybeds 并 republish 上线的。这里只放确定性、源直供的
    key,categoryId 永远不在其中。

    第一批扩展(2026-08-13):描述尺寸/重量不一致、错误 Item L/W/H、
    缺 KEY FEATURES。
    第二批扩展:错误/缺失 Item Weight、占位尺寸、中文源描述倾倒。
    第三批扩展:描述缺组装句、无来源 Assembly Status、源/几何明确的 Assembly Required、
    不适用属性、截断标题。类目、折叠、package_conflict、semantic_feature 仍不自动修。
    """
    if _task_succeeded_today('source_aspect_autofix'):
        logger.info("↪ 跳过源参数自动修复: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    picked = _pick_fresh_daily_live_audit_or_skip('source_aspect_autofix')
    if not picked:
        try:
            from scripts.semantic_rewrite import last_daily_audit_skip_message
            return True, last_daily_audit_skip_message()
        except Exception:
            return True, 'SKIP: no fresh daily live_audit'

    report_path, _data = picked
    run_task(
        'source_aspect_autofix',
        build_source_aspect_autofix_cmd(report_path),
        timeout_sec=TASK_TIMEOUT['source_aspect_autofix'],
    )


def task_missing_video_autofix():
    """限量同步 missing_video — 独立于 12:10 白名单,避免拖垮源参数修复。"""
    if _task_succeeded_today('missing_video_autofix'):
        logger.info("↪ 跳过缺视频同步: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    picked = _pick_fresh_daily_live_audit_or_skip('missing_video_autofix')
    if not picked:
        try:
            from scripts.semantic_rewrite import last_daily_audit_skip_message
            return True, last_daily_audit_skip_message()
        except Exception:
            return True, 'SKIP: no fresh daily live_audit'

    report_path, _data = picked
    run_task(
        'missing_video_autofix',
        build_missing_video_autofix_cmd(report_path),
        timeout_sec=TASK_TIMEOUT.get('missing_video_autofix', 7200),
    )


def task_source_refresh():
    """源内容刷新: 重抓 GIGA/大建源详情, 检测卖家侧内容漂移并修复本地快照。

    排在 11:30 listing_audit 之前, 让当日审计对比的是供应商当前真实源数据,
    而不是采集时的冻结快照。
    """
    if _task_succeeded_today('source_refresh'):
        logger.info("↪ 跳过源内容刷新: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    run_task(
        'source_refresh',
        [
            str(PROJECT_ROOT / 'scripts' / 'source_content_refresh.py'),
            '--email',
        ],
        timeout_sec=TASK_TIMEOUT['source_refresh'],
    )


def task_semantic_rewrite():
    """语义改写闭环: 读当日最新 audit 推导增量队列, 限量 apply 并邮件摘要。

    排在 11:30 listing_audit 之后 (12:30)。双闸仍要求 .env 中
    SEMANTIC_REWRITE_APPLY_ENABLED=1, 否则脚本会拒绝 --apply 并 exit 3。
    """
    if _task_succeeded_today('semantic_rewrite'):
        logger.info("↪ 跳过语义改写: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    picked = _pick_fresh_daily_live_audit_or_skip('semantic_rewrite')
    if not picked:
        try:
            from scripts.semantic_rewrite import last_daily_audit_skip_message
            return True, last_daily_audit_skip_message()
        except Exception:
            return True, 'SKIP: no fresh daily live_audit'

    run_task(
        'semantic_rewrite',
        [
            str(PROJECT_ROOT / 'scripts' / 'semantic_rewrite.py'),
            '--from-daily-audit',
            '--limit', str(SEMANTIC_REWRITE_DAILY_LIMIT),
            '--apply',
            '--email',
        ],
        timeout_sec=TASK_TIMEOUT['semantic_rewrite'],
    )


def task_order_recheck():
    """出单源复核: 新订单 SKU 立即重抓源并比对 live listing 声明, 发货前拦退款。"""
    run_task(
        'order_recheck',
        [
            str(PROJECT_ROOT / 'scripts' / 'order_source_recheck.py'),
            # Wider than the 6h cadence on purpose. A skipped run (2026-07-27
            # 21:xx) and a DNS failure (2026-07-28 09:26) each left a ~12h gap,
            # and an 8h lookback simply never saw the orders inside it. Rechecks
            # are deduped by (order_id, sku), so a wide window costs one extra
            # GetOrders page and re-examines nothing.
            '--hours-back', '48',
            '--email',
        ],
        timeout_sec=TASK_TIMEOUT['order_recheck'],
    )


def _env_flag_enabled(name: str, default: bool = True) -> bool:
    """Parse env feature flags. Empty/unset → default; 0/false/no/off → False."""
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == '':
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def task_finance_sync():
    """财务数字刷新: eBay 已付款订单 → finance_orders PnL + GIGA 关联.

    只写本地库, 不改 eBay/GIGA. 日报邮件与 Streamlit「💰 财务」依赖此表.
    """
    run_task(
        'finance_sync',
        [
            str(PROJECT_ROOT / 'scripts' / 'finance_sync_orders.py'),
            '--days', '30',
        ],
        timeout_sec=TASK_TIMEOUT['finance_sync'],
    )


def task_giga_dropship_push():
    """已成交单推 GIGA 一件代发.

    默认 dry-run. 开启: ENABLE_GIGA_DROPSHIP_PUSH=1 → live apply.
    推单后 GIGA 侧可能仍为 Unpaid, 需在 GIGA 付款后由 sync 回写运单.
    """
    cmd = [
        str(PROJECT_ROOT / 'scripts' / 'giga_dropship_push.py'),
        '--days', '14',
    ]
    if _env_flag_enabled('ENABLE_GIGA_DROPSHIP_PUSH', default=False):
        cmd.append('--apply')
        logger.info("[GIGA PUSH] live apply 已显式启用")
    else:
        logger.info("[GIGA PUSH] dry-run only (设置 ENABLE_GIGA_DROPSHIP_PUSH=1 才写入)")
    run_task('giga_dropship_push', cmd, timeout_sec=TASK_TIMEOUT['giga_dropship_push'])


def task_giga_dropship_sync():
    """GIGA 状态/运单 → eBay createShippingFulfillment.

    默认 dry-run. 开启: ENABLE_GIGA_EBAY_FULFILL=1 → 写入 eBay.
    """
    cmd = [str(PROJECT_ROOT / 'scripts' / 'giga_dropship_sync.py')]
    if _env_flag_enabled('ENABLE_GIGA_EBAY_FULFILL', default=False):
        cmd.append('--apply')
        logger.info("[GIGA SYNC] eBay 标发 apply 已显式启用")
    else:
        logger.info("[GIGA SYNC] dry-run only (设置 ENABLE_GIGA_EBAY_FULFILL=1 才写入)")
    run_task('giga_dropship_sync', cmd, timeout_sec=TASK_TIMEOUT['giga_dropship_sync'])


_RESUME_LOCK_SKIP_MESSAGE = 'Skipped (already running or recovering)'


def task_daily_full():
    """每日全量任务 (分析 + 库存同步 + 报告；智能调价仅周一/周四执行)"""
    if _is_ops_scheduler():
        logger.info("↪ ops 档 --task daily 转去库存运营包，避免子店跑主店全量")
        return task_ops_daily()

    # Mid-run crash with durable evidence (today's dead-pid lock): finish
    # remaining inventory only. Never use watchdog recovering alone — that
    # marker is also written for a late first launch after 09:50.
    if _should_resume_daily_inventory('daily_tasks'):
        now = datetime.now()
        info = _get_task_health('daily_tasks')
        status = str(info.get('status', '')).lower() or 'unknown'
        launch_token = uuid.uuid4().hex
        claimed, marker = _try_claim_inventory_resume_marker(
            'daily_tasks',
            launch_token,
            prior_status=status,
            now=now,
        )
        if not claimed:
            return True, f'Skipped (inventory resume claim lost or already consumed: {status})'
        exit75_retries = int((marker or {}).get('exit75_retries') or 0)

        def _on_claimed(_owner_token, _handshake):
            _mark_resume_handshake_claimed('daily_tasks', launch_token, now=now)

        logger.info(
            "↪ daily_tasks 今日有未完成库存同步证据 (status=%s)：--sync-only，禁止全量二次 apply",
            status,
        )
        ok, message = run_task(
            'daily_tasks',
            [str(PROJECT_ROOT / 'daily_tasks.py'), '--sync-only'],
            timeout_sec=TASK_TIMEOUT['daily_tasks'],
            on_worker_claimed=_on_claimed,
            preserve_health_on_handshake_miss=True,
        )
        # Exit 75 / handshake timeout / non-75 claim miss: worker never claimed —
        # leave health unchanged; marker stays handshake_claimed=False for retries.
        claim_miss = (not ok) and 'handshake failed' in message.lower()
        if (
            message == _RESUME_LOCK_SKIP_MESSAGE
            or 'handshake timed out' in message.lower()
            or claim_miss
        ):
            exit75_retries += 1
            prior_marker = _read_inventory_resume_marker('daily_tasks', now=now) or {}
            wrote = _write_inventory_resume_marker(
                'daily_tasks',
                {
                    **prior_marker,
                    'date': now.strftime('%Y%m%d'),
                    'launch_token': launch_token,
                    'launched_at': now.isoformat(),
                    'prior_status': status,
                    'outcome': 'exit75',
                    'handshake_claimed': False,
                    'exit75_retries': exit75_retries,
                    'last_exit75_at': datetime.now().isoformat(),
                    'never_claimed_retry_used': prior_marker.get('never_claimed_retry_used', False),
                    'last_claim_miss': bool(claim_miss),
                },
                now=now,
            )
            if not wrote:
                logger.warning(
                    "inventory resume exit75/claim-miss marker durable write failed "
                    "(in-memory fallback active)"
                )
            logger.info(
                "↪ inventory resume 未拿到锁 (exit75 retry %s/%s)，保持原 status=%s",
                exit75_retries,
                _RESUME_EXIT75_MAX,
                status,
            )
            if exit75_retries >= _RESUME_EXIT75_MAX:
                _emit_resume_alert_once(
                    'daily_tasks',
                    _RESUME_ALERT_KIND_EXHAUSTED,
                    (
                        f"daily_tasks: inventory resume handshake/exit75 retries exhausted "
                        f"({exit75_retries}/{_RESUME_EXIT75_MAX}); SKUs may remain unsynced "
                        "— not falling back to full daily apply"
                    ),
                    now=now,
                    marker_flag='exhausted_alert_emitted',
                )
            return True, message if message == _RESUME_LOCK_SKIP_MESSAGE else _RESUME_LOCK_SKIP_MESSAGE
        if ok:
            prior_marker = _read_inventory_resume_marker('daily_tasks', now=now) or {}
            if not _write_inventory_resume_marker(
                'daily_tasks',
                {
                    **prior_marker,
                    'date': now.strftime('%Y%m%d'),
                    'launch_token': launch_token,
                    'launched_at': now.isoformat(),
                    'prior_status': status,
                    'outcome': 'success',
                    'handshake_claimed': True,
                    'exit75_retries': exit75_retries,
                },
                now=now,
            ):
                logger.warning("inventory resume success marker durable write failed")
            update_health(
                'daily_tasks',
                'resumed_inventory',
                f'Inventory resume after {status}: {message}',
            )
            return True, f'Resumed inventory after {status}: {message}'
        prior_marker = _read_inventory_resume_marker('daily_tasks', now=now) or {}
        if not _write_inventory_resume_marker(
            'daily_tasks',
            {
                **prior_marker,
                'date': now.strftime('%Y%m%d'),
                'launch_token': launch_token,
                'launched_at': now.isoformat(),
                'prior_status': status,
                'outcome': 'failed',
                'handshake_claimed': True,
                'exit75_retries': exit75_retries,
                'message': message,
            },
            now=now,
        ):
            logger.warning("inventory resume failed marker durable write failed")
        update_health(
            'daily_tasks',
            'failed',
            f'Inventory resume after {status}: {message}',
        )
        return False, f'Resumed inventory after {status}: {message}'

    if _task_already_started_today('daily_tasks'):
        info = _get_task_health('daily_tasks')
        status = str(info.get('status', '')).lower() or 'unknown'
        logger.info("↪ 跳过每日全量任务: 今日已启动过 (status=%s)，禁止二次 apply", status)
        return True, f'Skipped (already started today: {status})'

    run_task(
        'daily_tasks',
        [str(PROJECT_ROOT / 'daily_tasks.py')],
        timeout_sec=TASK_TIMEOUT['daily_tasks'],
    )


def task_ops_daily():
    """子店运营包: 增量库存同步 + 幽灵缺货恢复 + 精简邮件."""
    if _task_succeeded_today('ops_daily'):
        logger.info("↪ 跳过子店运营任务: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    run_task(
        'ops_daily',
        [str(PROJECT_ROOT / 'daily_tasks.py'), '--ops-only'],
        timeout_sec=TASK_TIMEOUT['ops_daily'],
    )


# task_inventory_sync() 已移除 — daily_tasks.py (09:30) 已包含库存同步+邮件报告
# 推荐单独入口: python daily_tasks.py --sync-only
# 仅调试时再用: python src/plugins/inventory_sync/daily_sync.py --email


def task_auto_analyze():
    """自动分析采集产品"""
    run_task(
        'auto_analyze',
        [str(PROJECT_ROOT / 'daily_tasks.py'), '--analyze-only'],
        timeout_sec=TASK_TIMEOUT['auto_analyze'],
    )


def task_smart_reprice():
    """智能重新定价。主店走 daily_tasks 内部门控; 子店 ads 切片周一/周四调度."""
    if _task_succeeded_today('smart_reprice'):
        logger.info("↪ 跳过智能调价: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'smart_reprice',
        [str(PROJECT_ROOT / 'scripts' / 'batch_smart_reprice.py'), '--apply', '--email'],
        timeout_sec=TASK_TIMEOUT['smart_reprice'],
    )


def task_health_check():
    """每日销售健康诊断 (含自动修复定价偏高/低转化)"""
    if _task_succeeded_today('health_check'):
        logger.info("↪ 跳过销售健康诊断: 今日已成功执行，避免重复发送健康报告")
        return True, 'Skipped (already succeeded today)'

    run_task(
        'health_check',
        [str(PROJECT_ROOT / 'scripts' / 'sales_health_check.py'), '--auto-fix', '--email'],
        timeout_sec=TASK_TIMEOUT['health_check'],
    )


def task_promotion_rotate():
    """自动轮转 5% 店铺促销 (2天一期)"""
    run_task(
        'promotion_rotate',
        [str(PROJECT_ROOT / 'scripts' / 'auto_rotate_promotions.py')],  # email silenced; digest covers promo
        timeout_sec=1800,
    )


def _daily_tasks_ready_for_cro(task_label):
    if _task_succeeded_today('daily_tasks'):
        return True
    logger.info(f"↪ 跳过 {task_label}: daily_tasks 尚未成功完成，等待 CRO 队列生成")
    return False


def task_cro_consume():
    """CRO P1 改价消费 — 只落地 price_drop, 不执行 promote / 不开广告.

    依赖 09:30 daily_tasks 完成 (run_cro_diagnose 写队列), 故安排 10:00 触发.
    队列里的 promote 留在 pending, 不会进广告 API; 10:25 cro_promote 也默认跳过
    (scheduler_enable_cro_promote). 成功改价的 SKU 会被自动 mark_done.
    """
    if _task_succeeded_today('cro_consume'):
        logger.info("↪ 跳过 CRO 队列消费: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 队列消费'):
        return True, 'Skipped (waiting for daily_tasks)'

    run_task(
        'cro_consume',
        [str(PROJECT_ROOT / 'scripts' / 'batch_smart_reprice.py'),
         '--apply', '--from-cro-queue', '--email'],
        timeout_sec=TASK_TIMEOUT['cro_consume'],
    )


def task_listing_status_sync():
    """每日死链协调 — 把 eBay 已结束的 listing 在本地标 ENDED / 清 READY 草稿的
    死链 listing_id, 让 MI 重识别的"曾刊登→未出单→死链"候选自动变回可重发草稿.

    内含抓取完整性闸: ActiveList 分页不全时整批跳过, 绝不把在售误判死链.
    排在 mi_snapshot / auto_publish 之前, 保证发布用的是干净状态.
    """
    if _task_succeeded_today('listing_status_sync'):
        logger.info("↪ 跳过死链协调: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'listing_status_sync',
        [str(PROJECT_ROOT / 'src' / 'services' / 'listing_status_sync.py')],
        timeout_sec=TASK_TIMEOUT['listing_status_sync'],
    )


def _latest_mi_ready_skus(limit: int, reports_dir: Path | None = None, stock_lookup=None) -> list[str]:
    """Return eligible READY SKUs from today's latest MI opportunity snapshot."""
    reports = Path(reports_dir) if reports_dir else PROJECT_ROOT / 'reports'
    if not reports.is_dir():
        return []
    today = datetime.now().strftime('%Y%m%d')
    snapshots = sorted(
        reports.glob(f'mi_opportunities_{today}_*.json'),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not snapshots:
        return []
    try:
        data = json.loads(snapshots[0].read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        opportunities = data
    elif isinstance(data, dict):
        opportunities = data.get('opportunities') or []
    else:
        opportunities = []

    from src.utils.mi_opportunity_flow import load_factsheet_blocked_skus, select_mi_auto_publish_skus
    from src.utils.store_profile import get_store_profile

    store_kind = getattr(get_store_profile(), 'store_kind', 'furniture')
    exclude = load_factsheet_blocked_skus(PROJECT_ROOT / 'logs')
    return select_mi_auto_publish_skus(
        opportunities,
        limit=limit,
        store_kind=store_kind,
        stock_lookup=stock_lookup,
        exclude_skus=exclude,
    )


def task_auto_publish():
    """MI 机会自动刊登 — 把 READY 草稿发布到 eBay (质检硬门已强制在 batch_publish 内).

    安全默认 dry-run: 只有 ENABLE_MI_AUTO_PUBLISH=1 才真正上架 (不可逆对外操作).
    每次只允许发布最新 MI 快照中的 READY SKU; --limit 由 MI_AUTO_PUBLISH_LIMIT 控制.
    依赖当日 listing_status_sync 先跑完 (清掉死链 listing_id), 故安排在其后.
    """
    if _task_succeeded_today('auto_publish'):
        logger.info("↪ 跳过 MI 自动刊登: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    enable = os.getenv('ENABLE_MI_AUTO_PUBLISH', '').strip().lower() in ('1', 'true', 'yes', 'on')
    try:
        limit = max(1, int(os.getenv('MI_AUTO_PUBLISH_LIMIT', '10')))
    except ValueError:
        limit = 10

    from src.utils.mi_opportunity_flow import lookup_supplier_stock, summarize_mi_auto_publish_gates

    mi_skus = _latest_mi_ready_skus(limit, stock_lookup=lookup_supplier_stock)
    try:
        reports = PROJECT_ROOT / 'reports'
        today = datetime.now().strftime('%Y%m%d')
        snapshots = sorted(
            reports.glob(f'mi_opportunities_{today}_*.json'),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        ) if reports.is_dir() else []
        snapshot_opps = []
        if snapshots:
            data = json.loads(snapshots[0].read_text(encoding='utf-8'))
            if isinstance(data, list):
                snapshot_opps = data
            elif isinstance(data, dict):
                snapshot_opps = data.get('opportunities') or []
        gates = summarize_mi_auto_publish_gates(snapshot_opps)
        logger.info(
            "[AUTO-PUBLISH] snapshot gates: READY=%s score<%s=%s not_recommended=%s eligible=%s",
            gates['ready'],
            gates['min_score'],
            gates['below_min_score'],
            gates['not_recommended'],
            len(mi_skus),
        )
    except Exception as exc:
        logger.info("[AUTO-PUBLISH] snapshot gates unavailable: %s", exc)

    if not mi_skus:
        msg = 'Skipped (no eligible READY MI opportunities in latest snapshot)'
        update_health('auto_publish', 'success', msg)
        logger.info(f"[AUTO-PUBLISH] {msg}")
        return True, msg

    cmd = [
        str(PROJECT_ROOT / 'batch_publish.py'),
        '--limit', str(limit),
        '--sku-list', ','.join(mi_skus),
    ]
    if not enable:
        cmd.append('--dry-run')
        logger.info(
            f"[AUTO-PUBLISH] dry-run 预览 (ENABLE_MI_AUTO_PUBLISH 未开启), "
            f"MI SKUs={len(mi_skus)}, limit={limit}"
        )
    else:
        logger.info(f"[AUTO-PUBLISH] 真实刊登已启用, MI SKUs={len(mi_skus)}, limit={limit}")
    run_task('auto_publish', cmd, timeout_sec=TASK_TIMEOUT['auto_publish'])


def task_mi_snapshot():
    """F17 解耦 — MI 自动机会发现 + 快照 (从 45 分钟 daily_tasks 拆出独立定时).

    独立 subprocess + 自带 1h 超时, daily_tasks 卡顿/失败不再拖累 MI 每日产出.
    不依赖 daily_tasks 完成 (MI 从本地采集库存 + eBay Browse 发现, 无需当日改价队列).
    """
    if _task_succeeded_today('mi_snapshot'):
        logger.info("↪ 跳过 MI 快照: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'mi_snapshot',
        [str(PROJECT_ROOT / 'daily_tasks.py'), '--mi-only'],
        timeout_sec=TASK_TIMEOUT['mi_snapshot'],
    )


def task_cro_image_refresh():
    """CRO P1 image_refresh 消费 — 把 low_ctr 的产品主图重拼为本地完整多图."""
    if _task_succeeded_today('cro_image_refresh'):
        logger.info("↪ 跳过 CRO 图片刷新: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 图片刷新'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_image_refresh',
        [str(PROJECT_ROOT / 'scripts' / 'cro_image_refresh.py'),
         '--apply', '--limit', '80', '--email'],
        timeout_sec=TASK_TIMEOUT['cro_image_refresh'],
    )


def task_cro_fill_specifics():
    """CRO P1 fill_specifics 消费 — 给 low_cvr 产品补品类必填 aspects."""
    if _task_succeeded_today('cro_fill_specifics'):
        logger.info("↪ 跳过 CRO 补 specifics: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 补 specifics'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_fill_specifics',
        [str(PROJECT_ROOT / 'scripts' / 'cro_fill_specifics.py'),
         '--apply', '--limit', '80', '--email'],
        timeout_sec=TASK_TIMEOUT['cro_fill_specifics'],
    )


def task_cro_ops_snapshot():
    """Weekly CRO ops/governance snapshot with safe DB restore drill."""
    if _task_succeeded_today('cro_ops_snapshot'):
        logger.info("↪ 跳过 CRO ops 快照: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'cro_ops_snapshot',
        [str(PROJECT_ROOT / 'scripts' / 'cro_ops_snapshot.py'),
         '--output', str(PROJECT_ROOT / 'logs' / 'cro_ops_snapshot.json'),
         '--brief', str(PROJECT_ROOT / 'logs' / 'cro_weekly_improvement.md'),
         '--capacity-sample-log', str(PROJECT_ROOT / 'logs' / 'cro_capacity_samples.jsonl'),
         '--record-capacity-sample',
         '--dr-drill'],
        timeout_sec=TASK_TIMEOUT['cro_ops_snapshot'],
    )


def task_cro_send_offer():
    """CRO send_offer 消费 — 给 low_cvr SKU 的 interested buyers 发保本 offer.

    10:35; offer 价由 cro_offer_pricing 的地板价守门 (最低净利率 5%),
    折扣封顶 10%, 同 SKU 30 天频控, A/B 对照组不执行.
    """
    if _task_succeeded_today('cro_send_offer'):
        logger.info("↪ 跳过 CRO offer: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO offer'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_send_offer',
        [str(PROJECT_ROOT / 'scripts' / 'cro_send_offer.py'),
         '--apply', '--limit', '20', '--email'],
        timeout_sec=TASK_TIMEOUT['cro_send_offer'],
    )


def task_cro_lifecycle_detect():
    """CRO relist 生命周期候选检测 — 只写本地 candidate 行, 不动 eBay.

    10:40 (spec Scheduler Contract), 在 CRO 诊断与安全动作之后.
    withdraw/republish 执行不进调度器: revive_relist 保持人工批准,
    运营走 scripts/cro_relist_lifecycle.py --precheck/--execute.
    --execute 还需 store profile scheduler_enable_cro_relist（默认 false）,
    且当前仍在 eBay ActiveList 上的 SKU 记 still_live, 不 End.
    """
    if _task_succeeded_today('cro_lifecycle_detect'):
        logger.info("↪ 跳过 CRO 生命周期检测: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 生命周期检测'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_lifecycle_detect',
        [str(PROJECT_ROOT / 'scripts' / 'cro_relist_lifecycle.py'),
         '--detect', '--apply', '--limit', '200'],
        timeout_sec=TASK_TIMEOUT['cro_lifecycle_detect'],
    )


def task_cro_title_rewrite():
    """CRO title keyword enrichment — scheduled dry-run by default.

    Live title writes require an explicit environment opt-in:
    ENABLE_SCHEDULED_TITLE_REWRITE_APPLY=1.  This keeps routine schedule runs
    observable without reintroducing unreviewed factual changes.
    """
    if _task_succeeded_today('cro_title_rewrite'):
        logger.info("↪ 跳过 CRO 标题热词优化: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 标题热词优化'):
        return True, 'Skipped (waiting for daily_tasks)'

    raw_apply = os.getenv('ENABLE_SCHEDULED_TITLE_REWRITE_APPLY', '').strip().lower()
    apply_enabled = raw_apply in {'1', 'true', 'yes', 'on'}
    limit_env = (
        os.getenv('SCHEDULED_TITLE_REWRITE_APPLY_LIMIT', '50')
        if apply_enabled else
        os.getenv('SCHEDULED_TITLE_REWRITE_DRY_RUN_LIMIT', '50')
    )
    try:
        limit = max(1, min(50, int(limit_env)))
    except (TypeError, ValueError):
        limit = 50

    cmd = [
        str(PROJECT_ROOT / 'scripts' / 'cro_title_rewrite.py'),
        '--limit', str(limit),
        '--email',
    ]
    if apply_enabled:
        cmd.extend(['--apply', '--yes'])

    run_task(
        'cro_title_rewrite',
        cmd,
        timeout_sec=TASK_TIMEOUT['cro_title_rewrite'],
    )


def task_cro_lifecycle_evaluate():
    """CRO relist 生命周期观察评估 — 状态转移 + 软手段入队, 仅本地写入.

    10:50; evaluate 只做 published_new→observing→终态 的本地转移,
    needs_conversion_help 经 cro_action_queue 走软手段, 绝不 withdraw/republish.
    """
    if _task_succeeded_today('cro_lifecycle_evaluate'):
        logger.info("↪ 跳过 CRO 生命周期评估: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 生命周期评估'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_lifecycle_evaluate',
        [str(PROJECT_ROOT / 'scripts' / 'cro_relist_lifecycle.py'),
         '--evaluate', '--apply'],
        timeout_sec=TASK_TIMEOUT['cro_lifecycle_evaluate'],
    )


def task_cro_sentinel():
    """CRO 北极星指标告警 — 7d avg 跌 ≥ 5 分 或 当日恶化占比 ≥ 20% 时邮件.

    安排 10:30 (在 cro_consume 之后), 避开高峰邮件.
    """
    if _task_succeeded_today('cro_sentinel'):
        logger.info("↪ 跳过 CRO 北极星告警: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if not _daily_tasks_ready_for_cro('CRO 北极星告警'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_sentinel',
        [str(PROJECT_ROOT / 'scripts' / 'cro_sentinel.py'), '--email'],
        timeout_sec=600,
    )


def task_cro_learn_thresholds():
    """周日 02:00 — S21 阶段 1: 按 categoryId 学到 cro_thresholds_pending (不动生产)."""
    run_task(
        'cro_learn_thresholds',
        [str(PROJECT_ROOT / 'src' / 'services' / 'cro_thresholds.py'), '--pending'],
        timeout_sec=900,
    )


def task_cro_promote_thresholds():
    """周日 02:30 — S21 阶段 2+3: shadow 守门 + 安全则把 pending 推到生产."""
    if _task_succeeded_today('cro_promote_thresholds'):
        logger.info("↪ 跳过阈值 promote: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'cro_promote_thresholds',
        [str(PROJECT_ROOT / 'scripts' / 'cro_promote_thresholds.py'),
         '--apply', '--email'],
        timeout_sec=900,
    )


def task_cro_monthly_report():
    """S22 — 每月 1 日 09:45 跑 effect_audit + 阈值反哺融合月报."""
    if datetime.now().date().day != 1:
        update_health('cro_monthly_report', 'success', 'Skipped (not month start)')
        return True, 'Skipped (not month start)'
    if _task_succeeded_today('cro_monthly_report'):
        return True, 'Skipped (already succeeded today)'
    run_task(
        'cro_monthly_report',
        [str(PROJECT_ROOT / 'scripts' / 'cro_effect_audit.py'),
         '--monthly', '--email'],
        timeout_sec=1200,
    )


def task_cro_promote():
    """S23 — 每日执行 CRO promote 队列: 已推广则提 bid, 未推广则安全开广告.

    Owner rule (2026-10-26/27): bots must not automatically raise Promoted
    Listings ad rates. Gated by store-profile ``scheduler_enable_cro_promote``
    (default / absent = false). Manual ``scripts/cro_promote.py`` CLI remains.
    """
    if _task_succeeded_today('cro_promote'):
        return True, 'Skipped (already succeeded today)'
    if not _cro_promote_scheduler_enabled():
        logger.info(
            "↪ 跳过 CRO 推广执行: scheduler_enable_cro_promote 未开启 "
            "(默认关闭, 避免自动提 ad rate/bid)"
        )
        update_health(
            'cro_promote',
            'skipped',
            'Skipped (scheduler_enable_cro_promote off)',
        )
        return True, 'Skipped (scheduler_enable_cro_promote off)'
    if not _daily_tasks_ready_for_cro('CRO 推广执行'):
        return True, 'Skipped (waiting for daily_tasks)'
    run_task(
        'cro_promote',
        [str(PROJECT_ROOT / 'scripts' / 'cro_promote.py'),
         '--apply', '--limit', '200', '--email'],
        timeout_sec=TASK_TIMEOUT['cro_promote'],
    )


def task_cro_delist_email():
    """S25 — 周一 11:00: 给运营发死链下架候选 + magic-link (人工确认才下架)."""
    if _task_succeeded_today('cro_delist_email'):
        return True, 'Skipped (already succeeded today)'
    from src.utils.store_profile import get_store_profile
    base = os.environ.get('CRO_DELIST_BASE_URL', get_store_profile().server_base_url)
    run_task(
        'cro_delist_email',
        [str(PROJECT_ROOT / 'scripts' / 'cro_delist.py'),
         '--base-url', base, '--limit', '50', '--email'],
        timeout_sec=900,
    )


def task_ads_enroll():
    """子店广告入驻 — 确保 campaign 存在, 对未推广 live listing 走 create_ad_safe.

    不跑 CRO diagnose / cro_promote: 那条链路依赖 daily_tasks 入队, ops 档没有
    daily_tasks, 硬接会天天 skip. 入驻仍复用主店同一套利润/黑名单守卫.

    create_ad_safe 会新开广告。这个额外拦截只作用于主店 AquaVerve
    （``scheduled_ad_create_blocked``）。AquaRides / GrovePop 在
    ``scheduler_enable_ads`` 打开时仍按原路径跑。手动 CLI 不受影响。
    """
    if _task_succeeded_today('ads_enroll'):
        logger.info("↪ 跳过子店广告入驻: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if _main_scheduled_ad_create_blocked():
        logger.info(
            "↪ 跳过子店广告入驻: 主店 AquaVerve 且 scheduler_enable_cro_promote 未开启"
        )
        update_health('ads_enroll', 'skipped', MAIN_AD_CREATE_SKIP_MESSAGE)
        return True, MAIN_AD_CREATE_SKIP_MESSAGE

    run_task(
        'ads_enroll',
        [
            str(PROJECT_ROOT / 'scripts' / 'store_marketing.py'),
            '--levers', 'promoted',
            '--apply',
        ],
        timeout_sec=TASK_TIMEOUT['ads_enroll'],
    )


def task_ad_restore():
    """广告自动恢复审计 — 把因触底被关掉的广告在条件改善后重新打开 (Phase 3 闭环).

    依赖 09:30 daily_tasks 的跟价完成, 故安排在 09:40.
    重新打开走 create_ad_safe。这个额外拦截只作用于主店 AquaVerve
    （品牌身份与历史 mutex 相同）。其他店保持原路径。
    手动 ``scripts/ad_restore_audit.py`` 不受此开关影响。
    关广告 / bid 回滚不走这里。
    """
    if _task_succeeded_today('ad_restore'):
        logger.info("↪ 跳过广告恢复审计: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    if _main_scheduled_ad_restore_blocked():
        logger.info(
            "↪ 跳过广告恢复审计: 主店 AquaVerve 且 scheduler_enable_ad_restore / "
            "scheduler_enable_cro_promote 均未开启"
        )
        update_health('ad_restore', 'skipped', MAIN_AD_CREATE_SKIP_MESSAGE)
        return True, MAIN_AD_CREATE_SKIP_MESSAGE

    run_task(
        'ad_restore',
        [str(PROJECT_ROOT / 'scripts' / 'ad_restore_audit.py'), '--apply', '--email'],
        timeout_sec=TASK_TIMEOUT['ad_restore'],
    )


def task_smart_bid():
    """分级动态 bid 优化 (P3) — 高 CTR/转化 ↑ bid, 低 CTR/零销 ↓ bid.

    每条调整都被 PricingEngine 守门员复核 — 现价不支持则取可支持的最大 bid.
    每周二 10:00 运行, 给性能数据足够一周的样本量.

    Owner rule (2026-10-26/27): automatic bid *raises* require
    ``scheduler_enable_cro_promote``. When the flag is off (default), the
    scheduled run passes ``--no-raises`` so only lowers / no-ops apply.
    Manual ``scripts/batch_smart_bid.py --apply`` without ``--no-raises``
    may still raise.
    """
    if _task_succeeded_today('smart_bid'):
        logger.info("↪ 跳过智能 Bid: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'

    cmd = [
        str(PROJECT_ROOT / 'scripts' / 'batch_smart_bid.py'),
        '--apply', '--email',
    ]
    if _cro_promote_scheduler_enabled():
        logger.info("smart_bid: scheduler_enable_cro_promote on → raises allowed")
    else:
        cmd.append('--no-raises')
        logger.info(
            "smart_bid: scheduler_enable_cro_promote off → "
            "--no-raises (只允许降 bid / 不变)"
        )
    run_task(
        'smart_bid',
        cmd,
        timeout_sec=TASK_TIMEOUT['smart_bid'],
    )


def task_bid_rollback():
    """P5: smart_bid 7 天后回溯 — 提升 bid 未见效果则回退到 5%."""
    if _task_succeeded_today('bid_rollback'):
        logger.info("↪ 跳过 Bid 回溯: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'bid_rollback',
        [str(PROJECT_ROOT / 'scripts' / 'bid_rollback_audit.py'), '--apply', '--email'],
        timeout_sec=TASK_TIMEOUT['bid_rollback'],
    )


def task_blacklist_cleanup():
    """P7: 广告黑名单自动清理 — 连续 7 天现价支持 5% 广告则自动移出 (仅 auto)."""
    if _task_succeeded_today('blacklist_cleanup'):
        logger.info("↪ 跳过黑名单清理: 今日已成功执行")
        return True, 'Skipped (already succeeded today)'
    run_task(
        'blacklist_cleanup',
        [str(PROJECT_ROOT / 'scripts' / 'ad_blacklist_cleanup.py'), '--apply', '--email'],
        timeout_sec=TASK_TIMEOUT['blacklist_cleanup'],
    )


def task_guard_anomaly():
    """P8: 守门员异常告警 — 当日 reject/关广告数远高于 7 日均值则立即邮件."""
    # 不查 _task_succeeded_today: 脚本内部用 logs/guard_anomaly_<date>.json 自防重
    run_task(
        'guard_anomaly',
        [str(PROJECT_ROOT / 'scripts' / 'guard_anomaly_alert.py')],
        timeout_sec=TASK_TIMEOUT['guard_anomaly'],
    )


# ─── F32: MI 流水线自检 ──────────────────────────────────

def check_mi_pipeline_health(reports_dir: Path = None,
                              now: datetime = None,
                              today_only: bool = True) -> dict:
    """F32 — 体检 MI 流水线四件套：
    1) 当日是否有新快照 mi_opportunities_*.json
    2) 当日是否有日报归档 mi_digest_YYYYMMDD.html
    3) 长周期 trend 历史 mi_long_window_history.json 最新一条是否为今日
    4) 屏蔽名单文件是否可读

    返回 {ok: bool, status: str, severity: str, issues: [..], details: {...}}。
    """
    rdir = reports_dir or (PROJECT_ROOT / 'reports')
    ts = now or datetime.now()
    today = ts.strftime('%Y%m%d')
    issues: list = []
    details: dict = {}

    if not rdir.exists():
        return {
            "ok": False,
            "status": "fail",
            "severity": "high",
            "issues": ["reports/ 目录不存在"],
            "details": {},
        }

    # 1) 当日快照
    snaps_today = list(rdir.glob(f"mi_opportunities_{today}_*.json"))
    details["snapshots_today"] = len(snaps_today)
    if today_only and not snaps_today:
        issues.append(f"当日 ({today}) 无 MI 快照，run_mi_snapshot 可能未运行")

    # 2) 当日日报归档
    digest = rdir / f"mi_digest_{today}.html"
    details["digest_today_exists"] = digest.exists()
    if today_only and not digest.exists():
        issues.append(f"当日日报归档缺失: mi_digest_{today}.html (F25)")
    elif digest.exists():
        details["digest_references_today_snapshot"] = None
        details["digest_snapshot_name"] = None
        details["digest_count_matches_snapshot"] = None
        try:
            import re

            digest_html = digest.read_text(encoding='utf-8')
            matched_snapshot = None
            for snap in sorted(snaps_today, key=lambda path: path.stat().st_mtime, reverse=True):
                if snap.name in digest_html:
                    matched_snapshot = snap
                    break

            details["digest_references_today_snapshot"] = matched_snapshot is not None
            if today_only and snaps_today and not matched_snapshot:
                issues.append("当日日报归档内容未引用任何当日快照，可能被覆盖、过期或被测试样例污染")

            if matched_snapshot is not None:
                details["digest_snapshot_name"] = matched_snapshot.name
                try:
                    snap_data = json.loads(matched_snapshot.read_text(encoding='utf-8'))
                    expected_count = len(snap_data.get("opportunities") or [])
                    details["digest_snapshot_opportunity_count"] = expected_count
                    count_pattern = re.compile(
                        rf"共发现\s*<b>\s*{expected_count}\s*</b>\s*条机会"
                    )
                    details["digest_count_matches_snapshot"] = bool(
                        count_pattern.search(digest_html)
                    )
                    if today_only and not details["digest_count_matches_snapshot"]:
                        issues.append(
                            f"当日日报归档机会数与快照 {matched_snapshot.name} 不一致"
                        )
                except Exception as e:
                    details["digest_snapshot_opportunity_count"] = None
                    details["digest_count_matches_snapshot"] = None
                    issues.append(f"当日快照不可读，无法校验 digest 内容: {e}")
        except Exception as e:
            details["digest_references_today_snapshot"] = None
            details["digest_snapshot_name"] = None
            details["digest_count_matches_snapshot"] = None
            issues.append(f"日报归档不可读: {e}")

    # 3) 长周期 trend 历史
    trend_path = rdir / "mi_long_window_history.json"
    details["trend_history_exists"] = trend_path.exists()
    if trend_path.exists():
        try:
            data = json.loads(trend_path.read_text(encoding='utf-8'))
            if not isinstance(data, list):
                issues.append("trend 文件结构异常: 期望为 list")
                details["trend_entry_count"] = None
                details["trend_latest_date"] = None
            elif not data:
                details["trend_entry_count"] = 0
                details["trend_latest_date"] = None
                if today_only:
                    issues.append("长周期 trend 历史为空 (F27)")
            else:
                details["trend_entry_count"] = len(data)
                latest = data[-1].get("date")
                details["trend_latest_date"] = latest
                if today_only and latest != ts.strftime('%Y-%m-%d'):
                    issues.append(
                        f"长周期 trend 最新日期为 {latest}，非今日 (F27)"
                    )
        except Exception as e:
            issues.append(f"trend 文件不可读: {e}")
            details["trend_entry_count"] = None
            details["trend_latest_date"] = None
    else:
        details["trend_entry_count"] = 0
        details["trend_latest_date"] = None
        if today_only:
            issues.append("长周期 trend 历史缺失: mi_long_window_history.json (F27)")

    # 4) 屏蔽名单
    bl_path = rdir / "mi_blacklist.json"
    if bl_path.exists():
        try:
            json.loads(bl_path.read_text(encoding='utf-8'))
            details["blacklist_readable"] = True
        except Exception as e:
            details["blacklist_readable"] = False
            issues.append(f"mi_blacklist.json 不可读: {e}")
    else:
        details["blacklist_readable"] = None

    ok = len(issues) == 0
    return {
        "ok": ok,
        "status": "ok" if ok else "fail",
        "severity": "info" if ok else "high",
        "issues": issues,
        "details": details,
    }


def _daily_tasks_active_today(now: datetime = None) -> dict | None:
    """Return daily_tasks health when today's full task is still running."""
    ts = now or datetime.now()
    info = _get_task_health('daily_tasks')
    status = str(info.get('status', '')).lower()
    at_dt = _iso_at_or_none(info.get('at'))
    if (
        status in {'running', 'recovering'}
        and at_dt is not None
        and at_dt.date() == ts.date()
    ):
        return info
    return None


def _write_mi_self_check_health(result: dict, checked_at: datetime = None) -> None:
    """Persist MI self-check result without touching daily task success records."""
    ts = checked_at or datetime.now()
    health_payload = {}
    if HEALTH_FILE.exists():
        health_payload = json.loads(HEALTH_FILE.read_text(encoding='utf-8') or '{}')
    health_payload.setdefault('mi_self_check', {})
    health_payload['mi_self_check'] = {
        "checked_at": ts.isoformat(),
        **result,
    }
    status = str(result.get("status") or "").lower()
    if result.get("ok") and status == "ok":
        task_status = "success"
        task_message = "OK"
    elif status == "pending":
        task_status = "pending"
        task_message = result.get("details", {}).get("reason", "Pending")
    else:
        task_status = "failed"
        task_message = "; ".join(result.get("issues") or []) or status or "failed"
    health_payload.setdefault('tasks', {})['mi_self_check'] = {
        "status": task_status,
        "message": str(task_message)[:500],
        "at": ts.isoformat(),
        "duration_sec": 0.0,
    }
    HEALTH_FILE.parent.mkdir(parents=True, exist_ok=True)
    HEALTH_FILE.write_text(
        json.dumps(health_payload, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )


def task_mi_self_check():
    """F32 — MI 流水线自检（与 09:30 daily_tasks 解耦）。

    任一缺失 → 写入 _scheduler_health.json + 发一封中文邮件提醒。
    """
    try:
        checked_at = datetime.now()
        active_daily = _daily_tasks_active_today(now=checked_at)
        if active_daily:
            result = {
                "ok": True,
                "status": "pending",
                "severity": "info",
                "issues": [],
                "details": {
                    "reason": "daily_tasks still running; MI snapshot/digest may not be final yet",
                    "daily_tasks_status": active_daily.get("status"),
                    "daily_tasks_at": active_daily.get("at"),
                },
            }
            try:
                _write_mi_self_check_health(result, checked_at=checked_at)
            except Exception as we:
                logger.warning(f"MI self-check 写入 health 文件失败: {we}")
            logger.info("[MI SELF-CHECK] daily_tasks 仍在运行，等待后续检查")
            return True, "Pending: daily_tasks still running"

        result = check_mi_pipeline_health(now=checked_at)
        # 落地到 health 文件（不污染 daily 任务的成功记录）
        try:
            _write_mi_self_check_health(result, checked_at=checked_at)
        except Exception as we:
            logger.warning(f"MI self-check 写入 health 文件失败: {we}")

        if result["ok"]:
            logger.info("[MI SELF-CHECK] 流水线健康")
            return True, "OK"

        # 发邮件提醒
        try:
            from src.utils.email_sender import send_email
            issues_html = "".join(f"<li>{i}</li>" for i in result["issues"])
            details_html = "<br>".join(f"{k} = {v}" for k, v in result["details"].items())
            html = f"""
            <html><body style="font-family:'Microsoft YaHei',Arial,sans-serif;">
            <h2>🚨 MI 流水线自检发现 {len(result["issues"])} 项异常</h2>
            <p>检测时间: {datetime.now():%Y-%m-%d %H:%M}</p>
            <h3>异常列表</h3>
            <ul>{issues_html}</ul>
            <h3>诊断详情</h3>
            <p>{details_html}</p>
            <hr>
            <p style="color:#999;font-size:12px;">
              由 scheduler_daemon.task_mi_self_check 触发 ·
              排查：python scripts/mi_diagnose.py
            </p>
            </body></html>
            """
            send_email(
                f"🚨 MI 流水线自检异常 - {datetime.now():%Y-%m-%d}",
                html,
            )
            logger.warning(f"[MI SELF-CHECK] 已发送告警邮件: {result['issues']}")
        except Exception as ee:
            logger.error(f"MI self-check 邮件发送失败: {ee}")
        return False, "; ".join(result["issues"])
    except Exception as e:
        logger.error(f"task_mi_self_check 异常: {e}")
        return False, str(e)


# ─── 调度配置 ─────────────────────────────────────────────

def setup_schedule():
    """配置任务调度时间表（按 store_profile.scheduler_profile 分流）."""
    _reset_unreadable_ops_warning()
    schedule.clear()
    if _is_ops_scheduler():
        _setup_schedule_ops()
    else:
        _setup_schedule_full()


def _register_ops_job(job_name: str, register_fn, *, why_candidate: str = "") -> bool:
    """Register an ops job only when it is on the fail-closed allowlist."""
    if _job_is_allowed(job_name):
        register_fn()
        return True
    extra = f" ({why_candidate})" if why_candidate else ""
    _log_skip_disallowed(job_name, via=f"setup_schedule{extra}")
    return False


def _setup_schedule_ops():
    """子店 lean 档: 默认只装 ops_daily + order_recheck.

    Every other ops-catalog job is considered and skipped with a why-line.
    ads/QC flags cannot register a job that is not on scheduler_allowed_jobs.
    smart_reprice (Mon/Thu 15:45 --apply, after the afternoon QC chain) enters
    the table only when it is on the allowlist and the ads slice is on.
    """
    ops_time = _ops_daily_time()
    _register_ops_job(
        'ops_daily',
        lambda: schedule.every().day.at(ops_time).do(task_ops_daily).tag('daily', 'ops'),
    )
    _register_ops_job(
        'order_recheck',
        lambda: schedule.every(6).hours.do(task_order_recheck).tag('recurring', 'order_recheck'),
    )

    qc_on = _ops_qc_autofix_enabled()
    ads_on = _ops_ads_enabled()
    ads_why = "scheduler_enable_ads=true" if ads_on else "ads slice off"
    qc_why = "scheduler_enable_qc_autofix=true" if qc_on else "qc slice off"

    optional_jobs = (
        (
            'smart_reprice',
            ads_on,
            ads_why,
            lambda: (
                schedule.every().monday.at("15:45").do(task_smart_reprice).tag('weekly', 'smart_reprice'),
                schedule.every().thursday.at("15:45").do(task_smart_reprice).tag('weekly', 'smart_reprice'),
            ),
        ),
        (
            'ad_restore',
            ads_on,
            ads_why,
            lambda: schedule.every().day.at("09:40").do(task_ad_restore).tag('daily', 'ad_restore'),
        ),
        (
            'blacklist_cleanup',
            ads_on,
            ads_why,
            lambda: schedule.every().day.at("09:45").do(task_blacklist_cleanup).tag('daily', 'bl_cleanup'),
        ),
        (
            'guard_anomaly',
            ads_on,
            ads_why,
            lambda: schedule.every().day.at("09:50").do(task_guard_anomaly).tag('daily', 'guard_alert'),
        ),
        (
            'ads_enroll',
            ads_on,
            ads_why,
            lambda: schedule.every().day.at("10:25").do(task_ads_enroll).tag('daily', 'ads_enroll'),
        ),
        (
            'smart_bid',
            ads_on,
            ads_why,
            lambda: schedule.every().tuesday.at("10:00").do(task_smart_bid).tag('weekly', 'smart_bid'),
        ),
        (
            'bid_rollback',
            ads_on,
            ads_why,
            lambda: schedule.every().tuesday.at("11:00").do(task_bid_rollback).tag('weekly', 'bid_rollback'),
        ),
        (
            'promotion_rotate',
            ads_on,
            ads_why,
            lambda: schedule.every(6).hours.do(task_promotion_rotate).tag('recurring', 'promotion'),
        ),
        (
            'source_refresh',
            qc_on,
            qc_why,
            lambda: schedule.every().day.at("13:45").do(task_source_refresh).tag('daily', 'source_refresh'),
        ),
        (
            'listing_audit',
            qc_on,
            qc_why,
            lambda: schedule.every().day.at("14:00").do(task_listing_audit).tag('daily', 'listing_audit'),
        ),
        (
            'source_aspect_autofix',
            qc_on,
            qc_why,
            lambda: schedule.every().day.at("14:30").do(task_source_aspect_autofix).tag('daily', 'source_aspect_autofix'),
        ),
        (
            'semantic_rewrite',
            qc_on,
            qc_why,
            lambda: schedule.every().day.at("14:45").do(task_semantic_rewrite).tag('daily', 'semantic_rewrite'),
        ),
        (
            'missing_video_autofix',
            qc_on,
            qc_why,
            lambda: schedule.every().day.at("15:15").do(task_missing_video_autofix).tag('daily', 'missing_video_autofix'),
        ),
    )
    for job_name, slice_on, slice_why, register_fn in optional_jobs:
        if not _job_is_allowed(job_name):
            _log_skip_disallowed(job_name, via=f"setup_schedule ({slice_why})")
            continue
        if not slice_on:
            logger.info(
                "skip %s (setup_schedule): on allowlist but %s",
                job_name,
                slice_why,
            )
            continue
        register_fn()

    allow = _resolved_allowed_jobs() or frozenset()
    try:
        profile = get_store_profile()
        brand = profile.brand_name
        mutex = profile.resolved_scheduler_mutex_name()
    except Exception:
        brand = "(unreadable)"
        mutex = "(unreadable)"
    logger.info("调度表已配置 (scheduler_profile=ops):")
    logger.info(f"  店铺: {brand} | mutex={mutex}")
    logger.info(f"  allowlist: {sorted(allow)}")
    if _job_is_allowed('ops_daily'):
        logger.info(f"  {_ops_daily_time()}  库存运营包 (daily_tasks.py --ops-only)")
    if _job_is_allowed('order_recheck'):
        logger.info("  每 6h  出单源复核 (order_source_recheck --hours-back 48 --email)")


def _setup_schedule_full():
    """主店 full 档 — 保持现有全部定时任务."""
    # 09:15 — 财务订单同步 (eBay → finance_orders), 赶在 09:30 日报前刷新数字
    schedule.every().day.at("09:15").do(task_finance_sync).tag('daily', 'finance_sync')

    # 09:18 — 已成交未履约 → GIGA 推单 (默认 dry-run; 显式设 1 才 apply)
    schedule.every().day.at("09:18").do(task_giga_dropship_push).tag('daily', 'giga_push')

    # 09:22 — GIGA 运单回写 eBay (默认 dry-run; 显式设 1 才 apply)
    schedule.every().day.at("09:22").do(task_giga_dropship_sync).tag('daily', 'giga_sync')

    # 每天 09:30 — 全量任务 (分析+同步+报告)
    #   注意: daily_tasks.py 已包含库存同步；智能调价在同一流程里仅周一/周四执行
    schedule.every().day.at("09:30").do(task_daily_full).tag('daily', 'full')

    # 09:58 — 死链协调 (标 ENDED / 清 READY 死链 listing_id), 需在 MI 发布链路之前
    schedule.every().day.at("09:58").do(task_listing_status_sync).tag('daily', 'listing_sync')

    # F17 解耦 — 10:00 MI 机会发现快照 (独立于 45 分钟 daily_tasks, 自带超时)
    schedule.every().day.at("10:00").do(task_mi_snapshot).tag('daily', 'mi_snapshot')

    # F32 — 10:05 MI 流水线自检（在 mi_snapshot 之后, 验证当日快照/digest 已生成）
    schedule.every().day.at("10:05").do(task_mi_self_check).tag('daily', 'mi_check')

    # 10:10 — MI 机会自动刊登 (READY 草稿 → eBay); 默认 dry-run, 需 env 开关才真发布
    schedule.every().day.at("10:10").do(task_auto_publish).tag('daily', 'auto_publish')

    # 09:40 — 广告恢复 (create_ad_safe). 主店 AquaVerve 需 scheduler_enable_ad_restore 或 cro_promote
    schedule.every().day.at("09:40").do(task_ad_restore).tag('daily', 'ad_restore')
    # S25: 周一 11:00 给运营发死链下架候选 (magic-link 人工确认)
    schedule.every().monday.at("11:00").do(task_cro_delist_email).tag('weekly', 'cro_delist_email')

    # 每周二 10:00 分级 bid 优化 (需足量近 7 天性能数据)
    schedule.every().tuesday.at("10:00").do(task_smart_bid).tag('weekly', 'smart_bid')
    schedule.every().tuesday.at("11:00").do(task_bid_rollback).tag('weekly', 'bid_rollback')

    # 周日 02:00 学到 pending 表; 02:30 shadow 守门后 promote 到生产 (S21)
    schedule.every().sunday.at("02:00").do(task_cro_learn_thresholds).tag('weekly', 'cro_learn_thresholds')
    schedule.every().sunday.at("02:30").do(task_cro_promote_thresholds).tag('weekly', 'cro_promote_thresholds')
    schedule.every().sunday.at("03:00").do(task_cro_ops_snapshot).tag('weekly', 'cro_ops_snapshot')

    # S22 — 每天 09:55 检查是否月初 (脚本内自门控), 是则跑融合月报
    schedule.every().day.at("09:55").do(task_cro_monthly_report).tag('daily', 'cro_monthly_report')

    # 09:45 — 广告黑名单自动清理 (P7 — 连续7天安全则移出 auto_off_streak)
    schedule.every().day.at("09:45").do(task_blacklist_cleanup).tag('daily', 'bl_cleanup')

    # 09:50 — 守门员异常告警 (P8 — 当日数据 vs 7日均值)
    schedule.every().day.at("09:50").do(task_guard_anomaly).tag('daily', 'guard_alert')

    # 10:00 — CRO P1 改价消费 (主线: 把 daily_tasks 09:30 入队的转化率优化建议落地)
    schedule.every().day.at("10:00").do(task_cro_consume).tag('daily', 'cro_consume')

    # 10:15 — CRO P1 图片刷新 (本地多图 → 远端 inventory)
    schedule.every().day.at("10:15").do(task_cro_image_refresh).tag('daily', 'cro_image_refresh')

    # 10:20 — CRO P1 补 specifics (品类必填 aspects)
    schedule.every().day.at("10:20").do(task_cro_fill_specifics).tag('daily', 'cro_fill_specifics')

    # 10:25 — CRO promote (开广告/提 bid). 默认跳过, 需 scheduler_enable_cro_promote
    schedule.every().day.at("10:25").do(task_cro_promote).tag('daily', 'cro_promote')

    # 10:30 — CRO 北极星告警 (7d avg 跌 ≥ 5 分 / 恶化占比 ≥ 20%)
    schedule.every().day.at("10:30").do(task_cro_sentinel).tag('daily', 'cro_sentinel')

    # 10:35 — CRO send_offer (low_cvr → interested buyers 保本限时 offer)
    schedule.every().day.at("10:35").do(task_cro_send_offer).tag('daily', 'cro_send_offer')

    # 10:40 — CRO relist 生命周期候选检测 (本地 candidate 行, 不动 eBay)
    schedule.every().day.at("10:40").do(task_cro_lifecycle_detect).tag('daily', 'cro_lifecycle_detect')

    # 10:45 — CRO 标题热词优化 (默认 dry-run 生成报告; 显式 env 才 apply)
    schedule.every().day.at("10:45").do(task_cro_title_rewrite).tag('daily', 'cro_title_rewrite')

    # 10:50 — CRO relist 生命周期观察评估 (本地状态转移 + 软手段入队)
    schedule.every().day.at("10:50").do(task_cro_lifecycle_evaluate).tag('daily', 'cro_lifecycle_evaluate')

    # 10:55 — 源内容刷新 (重抓 GIGA 源详情, 检测卖家漂移, 修复本地快照; 供 11:30 审计使用)
    schedule.every().day.at("10:55").do(task_source_refresh).tag('daily', 'source_refresh')

    # 11:30 — 只读审计 live eBay 刊登内容 vs GIGA 原文，发现 AI 幻觉/事实偏差后发邮件
    schedule.every().day.at("11:30").do(task_listing_audit).tag('daily', 'listing_audit')

    # 12:30 — 语义改写闭环 (读当日 audit 增量队列, 限 80; 需 SEMANTIC_REWRITE_APPLY_ENABLED=1)
    schedule.every().day.at("12:10").do(task_source_aspect_autofix).tag('daily', 'source_aspect_autofix')
    schedule.every().day.at("13:00").do(task_missing_video_autofix).tag('daily', 'missing_video_autofix')
    schedule.every().day.at("12:30").do(task_semantic_rewrite).tag('daily', 'semantic_rewrite')

    # 每 6 小时 — 出单源复核 (新订单 SKU 源重抓 + live 声明比对, 发货前拦退款)
    # 单量不高, 6h 一轮足够; lookback 8h 留重叠, order_recheck_log 去重防重复告警
    schedule.every(6).hours.do(task_order_recheck).tag('recurring', 'order_recheck')

    # 每 4 小时 — 履约闭环: 推未推单 + 轮询运单回写 eBay + 刷新财务关联
    # 与 09:18/09:22 日班叠加; 推单/标发幂等 (本地 giga_fulfillment_orders 去重)
    schedule.every(4).hours.do(task_giga_dropship_push).tag('recurring', 'giga_push')
    schedule.every(4).hours.do(task_giga_dropship_sync).tag('recurring', 'giga_sync')
    schedule.every(4).hours.do(task_finance_sync).tag('recurring', 'finance_sync')

    # ⚠️ (旧) 10:00 库存同步已移除 — daily_tasks.py (09:30) 已包含库存同步
    # 之前 10:00 的 task_inventory_sync 会导致重复发送库存报告邮件 (内容不同)
    # 如果需要单独测试库存同步: python scheduler_daemon.py --task inventory

    # 每 2 小时 — 自动分析
    schedule.every(2).hours.do(task_auto_analyze).tag('recurring', 'analyze')

    # 每天 20:00 — 销售健康诊断 (含自动降价修复)
    schedule.every().day.at("20:00").do(task_health_check).tag('daily', 'health')

    # 每 6 小时 — 促销自动轮转 (2天一期 5% off)
    schedule.every(6).hours.do(task_promotion_rotate).tag('recurring', 'promotion')

    logger.info("调度表已配置:")
    logger.info("  标题优化: 已停用 (不会定时/补跑/手动执行优化脚本)")
    logger.info("  09:15  财务同步 (finance_sync_orders --days 30)")
    logger.info("  09:18  GIGA 推单 (默认 dry-run; ENABLE_GIGA_DROPSHIP_PUSH=1 才 apply)")
    logger.info("  09:22  GIGA→eBay 运单回写 (默认 dry-run; ENABLE_GIGA_EBAY_FULFILL=1 才 apply)")
    logger.info("  09:30  每日全量任务 (daily_tasks.py — 含库存同步+报告；智能调价仅周一/周四)")
    logger.info("  10:05  MI 流水线自检 (F32 — 异常发邮件)")
    logger.info(
        "  09:40  广告恢复审计 (主店 AquaVerve 默认跳过; "
        "scheduler_enable_ad_restore 或 cro_promote 才 ad_restore_audit --apply)"
    )
    logger.info(
        "  周二 10:00  分级 Bid 优化 (batch_smart_bid --apply --email"
        "[; --no-raises unless scheduler_enable_cro_promote])"
    )
    logger.info("  周二 11:00  Bid 7 天回溯 (bid_rollback_audit --apply --email; 只降不升)")
    logger.info("  周日 03:00  CRO ops 快照 + DB DR 演练 (cro_ops_snapshot)")
    logger.info("  09:45  广告黑名单自动清理 (P7 — ad_blacklist_cleanup)")
    logger.info("  09:50  守门员异常告警 (P8 — guard_anomaly_alert)")
    logger.info(
        "  10:00-10:20  CRO 队列自动执行 (改价/图/specifics; 不含 promote/开广告)"
    )
    logger.info(
        "  10:25  CRO promote (默认跳过, 需 scheduler_enable_cro_promote)"
    )
    logger.info("  10:45  CRO 标题热词优化 dry-run (显式 env 才 live apply)")
    logger.info("  10:55  源内容刷新 (source_content_refresh --email — 卖家漂移检测)")
    logger.info("  11:30  eBay/GIGA live listing 内容审计 (audit_fix_active_listings --live --email)")
    logger.info("  12:10  源参数写回 live (audit --source-report --fix --email,限定 Color/Material/描述重建)")
    logger.info("  13:00  缺视频限量同步 (audit --issue-type missing_video --fix-key __sync_video__ --limit 80 --email)")
    logger.info("  12:30  语义改写闭环 (semantic_rewrite --from-daily-audit --limit 80 --apply --email)")
    logger.info("  每 6h  出单源复核 (order_source_recheck --hours-back 48 --email)")
    logger.info("  每 4h  履约闭环 (giga push + sync + finance_sync)")
    logger.info("  20:00  销售健康诊断 (health_check --auto-fix --email)")
    logger.info("  每 2h  自动分析 (daily_tasks.py --analyze-only)")
    logger.info("  每 6h  促销轮转 (auto_rotate_promotions.py)")


# ─── 清理旧进程 ──────────────────────────────────────────

def cleanup_stale_processes():
    """清理可能残留的旧任务进程 (端口占用等)"""
    logger.info("清理残留进程...")
    killed = 0

    # 清理占用 8000 端口的旧 FastAPI 进程 — 仅在不是由 start.bat 管理时才清
    # 这里不清理 8000/8501 端口, 因为那是 start.bat 管理的服务进程
    # 仅清理可能残留的旧 daily_tasks / daily_optimize 窗口
    for title in ['Daily Tasks', 'Title Optimizer']:
        try:
            result = subprocess.run(
                ['taskkill', '/F', '/FI', f'WINDOWTITLE eq {title}*'],
                capture_output=True, text=True, timeout=10,
                creationflags=_worker_creation_flags(),
            )
            if 'SUCCESS' in result.stdout.upper():
                killed += 1
                logger.info(f"  已清理: {title} 窗口")
        except Exception:
            pass

    if killed:
        logger.info(f"  共清理 {killed} 个残留窗口")
    else:
        logger.info("  无残留进程")


# ─── 主循环 ──────────────────────────────────────────────

def run_once():
    """立即执行所有任务一次 (调试/手动触发)"""
    logger.info("=" * 60)
    logger.info("立即执行全部任务 (--once 模式)")
    logger.info("=" * 60)

    if _job_is_allowed('listing_audit'):
        task_listing_audit()
    else:
        _log_skip_disallowed('listing_audit', via='--once')
    if _job_is_allowed('ops_daily') or _job_is_allowed('daily_tasks'):
        task_daily_full()  # 已包含库存同步 + 智能调价
    else:
        _log_skip_disallowed('daily_tasks', via='--once')

    logger.info("全部任务执行完毕")


def recover_missed_tasks(log_when_clean=True):
    """检查并恢复错过的定时任务（例如电脑关机/休眠导致的）"""
    logger.info("检查是否有遗漏的定时任务...")
    now = datetime.now()
    recovered = []
    
    try:
        health = {}
        if HEALTH_FILE.exists():
            health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
        tasks = health.get('tasks', {})
        
        # 定义需要在 daemon 重启后补跑的关键定时任务。
        # 判断标准是: 已经过了今日的恢复窗口，且自今日计划时间之后还没有成功过。
        critical_tasks = _get_critical_recovery_tasks()

        ordered_tasks = sorted(
            critical_tasks,
            key=lambda item: (item.get('priority', 99), item['scheduled_time'])
        )

        for config in ordered_tasks:
            task_name = str(config['name'])
            if not _job_is_allowed(task_name):
                _log_skip_disallowed(task_name, via='检查是否有遗漏的定时任务')
                continue
            weekday = config.get('weekday')
            if weekday is not None and now.weekday() != int(weekday):
                continue

            scheduled_time = str(config.get('scheduled_time', '00:00'))
            try:
                scheduled_hour, scheduled_minute = [int(x) for x in scheduled_time.split(':', 1)]
            except Exception:
                logger.warning(f"  ⚠️ 任务 {task_name} scheduled_time 配置非法: {scheduled_time}")
                continue

            scheduled_dt = now.replace(
                hour=scheduled_hour, minute=scheduled_minute, second=0, microsecond=0
            )
            grace_minutes = int(config.get('recovery_grace_minutes', 10))
            recovery_window_start = scheduled_dt + timedelta(minutes=grace_minutes)

            # 今天已经成功执行过，不再补跑
            if _task_succeeded_today(task_name, now=now):
                continue

            resume_inventory = (
                task_name == 'daily_tasks'
                and _should_resume_daily_inventory(task_name, now=now)
            )
            # daily_tasks: started today blocks a second full apply, except the
            # recovering/interrupted + stale-lock inventory resume path.
            if (
                task_name == 'daily_tasks'
                and not resume_inventory
                and _task_already_started_today(task_name, now=now)
            ):
                continue
            
            # 未到补跑窗口（给定时任务留出执行时间）
            if now < recovery_window_start:
                continue

            depends_on = config.get('depends_on_success')
            if depends_on and not _task_succeeded_today(str(depends_on), now=now):
                continue

            if (
                not resume_inventory
                and _task_in_progress_or_recovered_today(task_name, scheduled_dt, now=now)
            ):
                continue

            last_run = _get_task_health(task_name).get('at', '')
            retrigger_skipped_audit = bool(
                last_run
                and task_name in {'source_aspect_autofix', 'semantic_rewrite', 'missing_video_autofix'}
                and str(_get_task_health(task_name).get('status', '')).lower() == 'skipped'
                and _newer_qualifying_audit_since(last_run, now=now)
            )
            if last_run and not resume_inventory and not retrigger_skipped_audit:
                try:
                    last_dt = datetime.fromisoformat(last_run)
                except (ValueError, TypeError):
                    continue
                if last_dt >= scheduled_dt:
                    continue
                logger.info(
                    f"  ⚠️ 发现遗漏任务: {config['label']} "
                    f"(上次运行: {last_run}, 今日计划: {scheduled_time})"
                )
            elif retrigger_skipped_audit:
                logger.info(
                    f"  ⚠️ 审计完成触发补跑: {config['label']} "
                    f"(此前跳过: {last_run}, 今日已有新审计)"
                )
            elif resume_inventory:
                logger.info(
                    f"  ⚠️ 恢复未完成库存同步: {config['label']} "
                    f"(status={_get_task_health(task_name).get('status')}, "
                    f"禁止全量二次 apply)"
                )
            else:
                logger.info(
                    f"  ⚠️ 发现遗漏任务: {config['label']} "
                    f"(无历史记录, 今日计划: {scheduled_time})"
                )

            recovered.append(task_name)
            if IS_DAEMON_PROCESS:
                update_health('_daemon', 'running', f'Recovering missed: {task_name}')
            config['func']()
        
        if recovered:
            logger.info(f"  已恢复 {len(recovered)} 个遗漏任务: {recovered}")
        elif log_when_clean:
            logger.info("  ✅ 没有遗漏的任务")
    except Exception as e:
        logger.error(f"  遗漏任务检查异常: {e}")


def _get_critical_recovery_tasks():
    """Return missed-task recovery entries for the active scheduler profile."""
    if _is_ops_scheduler():
        tasks = [
            {
                'name': 'ops_daily',
                'scheduled_time': _ops_daily_time(),
                'recovery_grace_minutes': 20,
                'func': task_ops_daily,
                'label': '子店库存运营包',
                'priority': 20,
            },
        ]
        if _ops_ads_enabled():
            tasks.extend(
                [
                    {
                        'name': 'smart_reprice',
                        'scheduled_time': '15:45',
                        'recovery_grace_minutes': 20,
                        'func': task_smart_reprice,
                        'label': '子店智能调价',
                        'priority': 25,
                        'weekday': 0,
                    },
                    {
                        'name': 'smart_reprice',
                        'scheduled_time': '15:45',
                        'recovery_grace_minutes': 20,
                        'func': task_smart_reprice,
                        'label': '子店智能调价',
                        'priority': 26,
                        'weekday': 3,
                    },
                    {
                        'name': 'ad_restore',
                        'scheduled_time': '09:40',
                        'recovery_grace_minutes': 20,
                        'func': task_ad_restore,
                        'label': '广告恢复审计',
                        'priority': 30,
                    },
                    {
                        'name': 'ads_enroll',
                        'scheduled_time': '10:25',
                        'recovery_grace_minutes': 20,
                        'func': task_ads_enroll,
                        'label': '子店广告入驻',
                        'priority': 40,
                    },
                ]
            )
        if _ops_qc_autofix_enabled():
            tasks.extend(
                [
                    {
                        'name': 'source_refresh',
                        'scheduled_time': '13:45',
                        'recovery_grace_minutes': 20,
                        'func': task_source_refresh,
                        'label': '源内容刷新',
                        'priority': 45,
                    },
                    {
                        'name': 'listing_audit',
                        'scheduled_time': '14:00',
                        'recovery_grace_minutes': 15,
                        'func': task_listing_audit,
                        'label': '刊登内容审计',
                        'priority': 50,
                    },
                    {
                        'name': 'source_aspect_autofix',
                        'scheduled_time': '14:30',
                        'recovery_grace_minutes': 20,
                        'func': task_source_aspect_autofix,
                        'label': '源参数自动修复',
                        'priority': 52,
                        'depends_on_success': 'listing_audit',
                    },
                    {
                        'name': 'semantic_rewrite',
                        'scheduled_time': '14:45',
                        'recovery_grace_minutes': 20,
                        'func': task_semantic_rewrite,
                        'label': '语义改写闭环',
                        'priority': 54,
                        'depends_on_success': 'listing_audit',
                    },
                    {
                        'name': 'missing_video_autofix',
                        'scheduled_time': '15:15',
                        'recovery_grace_minutes': 25,
                        'func': task_missing_video_autofix,
                        'label': '缺视频限量同步',
                        'priority': 56,
                        'depends_on_success': 'listing_audit',
                    },
                ]
            )
        return [task for task in tasks if _job_is_allowed(str(task['name']))]

    tasks = [
            {
                'name': 'finance_sync',
                'scheduled_time': '09:15',
                'recovery_grace_minutes': 15,
                'func': task_finance_sync,
                'label': '财务订单同步',
                'priority': 12,
            },
            {
                'name': 'giga_dropship_push',
                'scheduled_time': '09:18',
                'recovery_grace_minutes': 15,
                'func': task_giga_dropship_push,
                'label': 'GIGA 推单',
                'priority': 14,
            },
            {
                'name': 'giga_dropship_sync',
                'scheduled_time': '09:22',
                'recovery_grace_minutes': 15,
                'func': task_giga_dropship_sync,
                'label': 'GIGA 运单回写 eBay',
                'priority': 16,
            },
            {
                'name': 'daily_tasks',
                'scheduled_time': '09:30',
                'recovery_grace_minutes': 20,
                'func': task_daily_full,
                'label': '每日全量任务',
                'priority': 20,
            },
            {
                'name': 'listing_status_sync',
                'scheduled_time': '09:58',
                'recovery_grace_minutes': 15,
                'func': task_listing_status_sync,
                'label': '死链协调',
                'priority': 23,   # 先于 mi_snapshot(25)/auto_publish, 清干净死链再发布
            },
            {
                'name': 'mi_snapshot',
                'scheduled_time': '10:00',
                'recovery_grace_minutes': 15,
                'func': task_mi_snapshot,
                'label': 'MI 机会发现快照',
                'priority': 25,   # 先于 mi_self_check(30), 让自检验证到当日快照
            },
            {
                'name': 'auto_publish',
                'scheduled_time': '10:10',
                'recovery_grace_minutes': 20,
                'func': task_auto_publish,
                'label': 'MI 自动刊登',
                'priority': 35,   # 在 mi_snapshot/self_check 之后
            },
            {
                'name': 'mi_self_check',
                'scheduled_time': '10:05',
                'recovery_grace_minutes': 10,
                'func': task_mi_self_check,
                'label': 'MI 流水线自检',
                'priority': 30,
            },
            {
                'name': 'ad_restore',
                'scheduled_time': '09:40',
                'recovery_grace_minutes': 10,
                'func': task_ad_restore,
                'label': '广告恢复审计',
                'priority': 40,
            },
            {
                'name': 'blacklist_cleanup',
                'scheduled_time': '09:45',
                'recovery_grace_minutes': 10,
                'func': task_blacklist_cleanup,
                'label': '广告黑名单清理',
                'priority': 50,
            },
            {
                'name': 'guard_anomaly',
                'scheduled_time': '09:50',
                'recovery_grace_minutes': 10,
                'func': task_guard_anomaly,
                'label': '守门员异常告警',
                'priority': 60,
            },
            {
                'name': 'cro_monthly_report',
                'scheduled_time': '09:55',
                'recovery_grace_minutes': 10,
                'func': task_cro_monthly_report,
                'label': 'CRO 月报门控',
                'priority': 70,
            },
            {
                'name': 'cro_consume',
                'scheduled_time': '10:00',
                'recovery_grace_minutes': 30,
                'func': task_cro_consume,
                'label': 'CRO 改价消费',
                'priority': 80,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'smart_bid',
                'scheduled_time': '10:00',
                'recovery_grace_minutes': 30,
                'func': task_smart_bid,
                'label': '智能 Bid',
                'priority': 85,
                'weekday': 1,
            },
            {
                'name': 'cro_image_refresh',
                'scheduled_time': '10:15',
                'recovery_grace_minutes': 30,
                'func': task_cro_image_refresh,
                'label': 'CRO 图片刷新',
                'priority': 90,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_fill_specifics',
                'scheduled_time': '10:20',
                'recovery_grace_minutes': 30,
                'func': task_cro_fill_specifics,
                'label': 'CRO 补 specifics',
                'priority': 100,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_promote',
                'scheduled_time': '10:25',
                'recovery_grace_minutes': 30,
                'func': task_cro_promote,
                'label': 'CRO promote（默认关）',
                'priority': 110,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_sentinel',
                'scheduled_time': '10:30',
                'recovery_grace_minutes': 30,
                'func': task_cro_sentinel,
                'label': 'CRO 北极星告警',
                'priority': 120,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_send_offer',
                'scheduled_time': '10:35',
                'recovery_grace_minutes': 30,
                'func': task_cro_send_offer,
                'label': 'CRO 保本 Offer',
                'priority': 121,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_lifecycle_detect',
                'scheduled_time': '10:40',
                'recovery_grace_minutes': 30,
                'func': task_cro_lifecycle_detect,
                'label': 'CRO 生命周期检测',
                'priority': 122,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_title_rewrite',
                'scheduled_time': '10:45',
                'recovery_grace_minutes': 20,
                'func': task_cro_title_rewrite,
                'label': 'CRO 标题热词优化',
                'priority': 123,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'cro_lifecycle_evaluate',
                'scheduled_time': '10:50',
                'recovery_grace_minutes': 30,
                'func': task_cro_lifecycle_evaluate,
                'label': 'CRO 生命周期评估',
                'priority': 124,
                'depends_on_success': 'daily_tasks',
            },
            {
                'name': 'bid_rollback',
                'scheduled_time': '11:00',
                'recovery_grace_minutes': 20,
                'func': task_bid_rollback,
                'label': 'Bid 7 天回溯',
                'priority': 125,
                'weekday': 1,
            },
            {
                'name': 'cro_delist_email',
                'scheduled_time': '11:00',
                'recovery_grace_minutes': 20,
                'func': task_cro_delist_email,
                'label': 'CRO 下架候选邮件',
                'priority': 130,
                'weekday': 0,
            },
            {
                'name': 'source_refresh',
                'scheduled_time': '10:55',
                'recovery_grace_minutes': 20,
                'func': task_source_refresh,
                'label': '源内容刷新',
                'priority': 135,   # 必须在 listing_audit(140) 之前, 审计要用新鲜源快照
            },
            {
                'name': 'listing_audit',
                'scheduled_time': '11:30',
                'recovery_grace_minutes': 15,
                'func': task_listing_audit,
                'label': '刊登内容审计',
                'priority': 140,
            },
            {
                'name': 'source_aspect_autofix',
                'scheduled_time': '12:10',
                'recovery_grace_minutes': 20,
                'func': task_source_aspect_autofix,
                'label': '源参数自动修复',
                'priority': 142,
                'depends_on_success': 'listing_audit',
            },
            {
                'name': 'semantic_rewrite',
                'scheduled_time': '12:30',
                'recovery_grace_minutes': 20,
                'func': task_semantic_rewrite,
                'label': '语义改写闭环',
                'priority': 145,  # listing_audit(140) 之后
                'depends_on_success': 'listing_audit',
            },
            {
                'name': 'missing_video_autofix',
                'scheduled_time': '13:00',
                'recovery_grace_minutes': 25,
                'func': task_missing_video_autofix,
                'label': '缺视频限量同步',
                'priority': 146,
                'depends_on_success': 'listing_audit',
            },
            {
                'name': 'health_check',
                'scheduled_time': '20:00',
                'recovery_grace_minutes': 10,
                'func': task_health_check,
                'label': '销售健康诊断',
                'priority': 200,
            },
            {
                'name': 'cro_learn_thresholds',
                'scheduled_time': '02:00',
                'recovery_grace_minutes': 20,
                'func': task_cro_learn_thresholds,
                'label': 'CRO 阈值学习',
                'priority': 300,
                'weekday': 6,
            },
            {
                'name': 'cro_promote_thresholds',
                'scheduled_time': '02:30',
                'recovery_grace_minutes': 20,
                'func': task_cro_promote_thresholds,
                'label': 'CRO 阈值推广',
                'priority': 310,
                'weekday': 6,
            },
            {
                'name': 'cro_ops_snapshot',
                'scheduled_time': '03:00',
                'recovery_grace_minutes': 20,
                'func': task_cro_ops_snapshot,
                'label': 'CRO ops 快照',
                'priority': 320,
                'weekday': 6,
            },
        ]
    return tasks


def run_daemon():
    """启动守护进程主循环"""
    global IS_DAEMON_PROCESS
    acquire_lock()
    IS_DAEMON_PROCESS = True
    if request_system_awake(True):
        atexit.register(request_system_awake, False)

    logger.info("=" * 60)
    profile = get_store_profile()
    logger.info(f"Dajian Listing Tool 调度守护进程启动")
    logger.info(
        f"scheduler_profile={_scheduler_profile_name()} "
        f"brand={profile.brand_name} "
        f"mutex={profile.resolved_scheduler_mutex_name()}"
    )
    logger.info(f"PID: {os.getpid()}")
    logger.info(f"Python: {sys.executable}")
    logger.info(f"Project: {PROJECT_ROOT}")
    logger.info("=" * 60)

    # Heartbeat first. recover_missed_tasks can run for hours; if health is
    # still the old PID, watchdog treats this process as dead and respawns.
    update_health('_daemon', 'running', f'Started at {datetime.now().isoformat()}')

    cleanup_stale_processes()
    setup_schedule()
    clear_stale_running_tasks()
    
    # 恢复错过的任务
    recover_missed_tasks()

    # 更新初始健康状态
    update_health('_daemon', 'running', f'Started at {datetime.now().isoformat()}')

    # 优雅退出
    running = True

    def signal_handler(signum, frame):
        nonlocal running
        logger.info(f"收到信号 {signum}, 准备退出...")
        running = False

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    if sys.platform == 'win32':
        signal.signal(signal.SIGBREAK, signal_handler)

    # 主循环
    heartbeat_interval = 300  # 5分钟心跳
    last_heartbeat = time.time()

    logger.info("进入调度循环 (Ctrl+C 退出)...")
    logger.info(f"下一个任务: {schedule.next_run()}")

    while running:
        try:
            now = time.time()
            if now - last_heartbeat >= heartbeat_interval:
                recover_missed_tasks(log_when_clean=False)
                next_run = schedule.next_run()
                update_health('_daemon', 'running',
                            f'Heartbeat OK | Next: {next_run}')
                last_heartbeat = now

            schedule.run_pending()

            # 短睡眠, 便于响应 Ctrl+C
            time.sleep(30)

        except KeyboardInterrupt:
            break
        except Exception as e:
            logger.error(f"调度循环异常: {e}")
            import traceback
            logger.error(traceback.format_exc())
            time.sleep(60)  # 异常后等待 1 分钟再重试

    logger.info("调度守护进程已停止")
    update_health('_daemon', 'stopped', f'Stopped at {datetime.now().isoformat()}')


def main():
    parser = argparse.ArgumentParser(description='Dajian Listing Tool 后台调度守护进程')
    parser.add_argument('--once', action='store_true',
                       help='立即执行全部任务一次后退出')
    parser.add_argument('--task', type=str,
                       choices=['title', 'listing_audit', 'source_aspect_autofix', 'missing_video_autofix', 'daily', 'ops_daily', 'analyze', 'reprice', 'health', 'promotion', 'mi_snapshot', 'mi_self_check', 'listing_status_sync', 'auto_publish', 'ad_restore', 'ads_enroll', 'blacklist_cleanup', 'guard_anomaly', 'cro_monthly_report', 'cro_consume', 'smart_bid', 'cro_image_refresh', 'cro_fill_specifics', 'cro_promote', 'cro_sentinel', 'bid_rollback', 'cro_delist_email', 'cro_ops', 'cro_lifecycle_detect', 'cro_title_rewrite', 'cro_lifecycle_evaluate', 'cro_send_offer', 'source_refresh', 'order_recheck', 'semantic_rewrite', 'finance_sync', 'giga_dropship_push', 'giga_dropship_sync'],
                       help='立即执行指定单个任务后退出')
    parser.add_argument('--status', action='store_true',
                       help='显示守护进程状态')
    args = parser.parse_args()

    # 让调度进程本身读取 .env, 使任务级开关 (ENABLE_MI_AUTO_PUBLISH 等) 在守护进程
    # 里可见 — task_* 在启动子进程前用 os.getenv 决定 dry-run/apply, 故必须在父进程。
    # 仅在真正启动 (main) 时加载, 不影响模块导入/测试。
    try:
        from dotenv import load_dotenv
        load_dotenv(PROJECT_ROOT / '.env')
    except Exception:
        pass

    if args.status:
        show_status()
        return

    if MAINTENANCE_FILE.exists():
        logger.critical(f"维护锁存在，拒绝启动调度器: {MAINTENANCE_FILE}")
        raise SystemExit(2)

    try:
        database_report = validate_runtime_database(PROJECT_ROOT / 'ebay_collection.db')
    except Exception as exc:
        logger.critical(f"数据库启动检查失败，拒绝运行任何任务: {exc}")
        raise SystemExit(2) from exc
    logger.info(
        "数据库启动检查通过: integrity=%s, links=%s, pages=%s",
        database_report.integrity_check,
        database_report.link_count,
        database_report.page_count,
    )

    if args.task:
        task_map = {
            'title': task_title_optimize,
            'listing_audit': task_listing_audit,
            'source_aspect_autofix': task_source_aspect_autofix,
            'missing_video_autofix': task_missing_video_autofix,
            'daily': task_daily_full,
            'ops_daily': task_ops_daily,
            'analyze': task_auto_analyze,
            'reprice': task_smart_reprice,
            'health': task_health_check,
            'promotion': task_promotion_rotate,
            'mi_snapshot': task_mi_snapshot,
            'mi_self_check': task_mi_self_check,
            'listing_status_sync': task_listing_status_sync,
            'auto_publish': task_auto_publish,
            'ad_restore': task_ad_restore,
            'ads_enroll': task_ads_enroll,
            'blacklist_cleanup': task_blacklist_cleanup,
            'guard_anomaly': task_guard_anomaly,
            'cro_monthly_report': task_cro_monthly_report,
            'cro_consume': task_cro_consume,
            'smart_bid': task_smart_bid,
            'cro_image_refresh': task_cro_image_refresh,
            'cro_fill_specifics': task_cro_fill_specifics,
            'cro_promote': task_cro_promote,
            'cro_sentinel': task_cro_sentinel,
            'bid_rollback': task_bid_rollback,
            'cro_delist_email': task_cro_delist_email,
            'cro_ops': task_cro_ops_snapshot,
            'cro_lifecycle_detect': task_cro_lifecycle_detect,
            'cro_title_rewrite': task_cro_title_rewrite,
            'cro_lifecycle_evaluate': task_cro_lifecycle_evaluate,
            'cro_send_offer': task_cro_send_offer,
            'source_refresh': task_source_refresh,
            'order_recheck': task_order_recheck,
            'semantic_rewrite': task_semantic_rewrite,
            'finance_sync': task_finance_sync,
            'giga_dropship_push': task_giga_dropship_push,
            'giga_dropship_sync': task_giga_dropship_sync,
        }
        alias_to_job = {
            'daily': 'ops_daily' if _is_ops_scheduler() else 'daily_tasks',
            'reprice': 'smart_reprice',
            'health': 'health_check',
            'promotion': 'promotion_rotate',
            'cro_ops': 'cro_ops_snapshot',
        }
        job_name = alias_to_job.get(args.task, args.task)
        if not _job_is_allowed(job_name):
            _log_skip_disallowed(job_name, via=f'--task {args.task}')
            return
        task_map[args.task]()
        return

    if args.once:
        run_once()
        return

    # 默认: 守护进程模式
    run_daemon()


def show_status():
    """显示守护进程和任务状态"""
    print("=" * 55)
    print("  Dajian Listing Tool — 调度器状态")
    print("=" * 55)

    # PID 检查
    if PID_FILE.exists():
        try:
            pid = int(PID_FILE.read_text().strip())
            alive = _is_pid_alive(pid)
            status = "🟢 运行中" if alive else "🔴 已停止 (残留PID)"
            print(f"\n守护进程: {status} (PID={pid})")
        except Exception:
            print("\n守护进程: ⚪ 未知")
    else:
        fallback_printed = False
        if HEALTH_FILE.exists():
            try:
                health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
                health_pid = int(health.get('daemon_pid') or 0)
                if health_pid and _is_pid_alive(health_pid):
                    print(f"\n守护进程: 🟡 运行中但 PID 文件缺失 (PID={health_pid})")
                    fallback_printed = True
            except Exception:
                pass
        if not fallback_printed:
            print("\n守护进程: ⚪ 未启动")

    # 健康状态
    if HEALTH_FILE.exists():
        try:
            health = json.loads(HEALTH_FILE.read_text(encoding='utf-8'))
            alive_at = health.get('daemon_alive_at', 'N/A')
            print(f"最后心跳: {alive_at}")
            print(f"\n任务状态:")
            display_tasks = dict(health.get('tasks', {}) or {})
            if isinstance(health.get('mi_self_check'), dict):
                mi_info = dict(health['mi_self_check'])
                if mi_info.get('checked_at') and not mi_info.get('at'):
                    mi_info['at'] = mi_info['checked_at']
                if mi_info.get('status') == 'ok':
                    mi_info['status'] = 'success'
                    mi_info['message'] = 'OK'
                display_tasks['mi_self_check'] = mi_info
            for name, info in display_tasks.items():
                if name.startswith('_'):
                    continue
                st = info.get('status', '?')
                at = info.get('at', '?')[:19]
                dur = info.get('duration_sec', 0)
                icon = {'success': '✅', 'failed': '❌', 'timeout': '⏰',
                        'running': '🔄', 'pending': '⏳', 'recovering': '🔄',
                        'ok': '✅', 'skipped': '⏭'}.get(st, '⚪')
                msg = str(info.get('message') or '').strip()
                extra = f" | {msg}" if st == 'skipped' and msg else ""
                print(f"  {icon} {name:20s} | {st:8s} | {at} | {dur:.0f}s{extra}")
        except Exception:
            print("  (无法读取健康状态)")
    else:
        print("\n  (无健康状态文件)")
    print()


if __name__ == '__main__':
    main()
