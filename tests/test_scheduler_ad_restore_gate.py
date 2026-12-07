"""scheduler_enable_ad_restore unblocks Main ad_restore without bid raises."""
from __future__ import annotations

import importlib.util
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'scheduler_daemon_ad_restore', ROOT / 'scheduler_daemon.py'
)
scheduler_daemon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scheduler_daemon)


def _profile(**overrides):
    from src.utils.store_profile import StoreProfile

    fields = {'brand_name': 'AquaVerve', 'scheduler_profile': 'full'}
    fields.update(overrides)
    return StoreProfile(**fields)


class AdRestoreGateProfileTests(unittest.TestCase):
    def test_main_default_blocks_ad_restore(self):
        p = _profile()
        self.assertFalse(p.scheduler_enable_ad_restore)
        self.assertTrue(p.scheduled_ad_restore_blocked)

    def test_main_ad_restore_flag_unblocks_restore_only(self):
        p = _profile(scheduler_enable_ad_restore=True)
        self.assertFalse(p.scheduled_ad_restore_blocked)
        # ads_enroll / queued promote and bid raises stay gated.
        self.assertTrue(p.scheduled_ad_create_blocked)
        self.assertFalse(p.cro_promote_scheduler_enabled)

    def test_main_promote_flag_still_unblocks_restore(self):
        p = _profile(scheduler_enable_cro_promote=True)
        self.assertFalse(p.scheduled_ad_restore_blocked)

    def test_substore_never_blocked(self):
        p = _profile(brand_name='GrovePop', scheduler_profile='ops')
        self.assertFalse(p.scheduled_ad_restore_blocked)

    def test_yaml_key_loads_from_server_section(self):
        from src.utils.store_profile import load_store_profile

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / 'p.yaml'
            f.write_text(textwrap.dedent(
                """
                store:
                  brand_name: AquaVerve
                server:
                  scheduler_enable_ad_restore: true
                """
            ), encoding='utf-8')
            p = load_store_profile(f)
        self.assertTrue(p.scheduler_enable_ad_restore)
        self.assertFalse(p.scheduled_ad_restore_blocked)

    def test_tracked_main_yaml_enables_restore_but_not_raises(self):
        from src.utils.store_profile import load_store_profile

        p = load_store_profile(ROOT / 'config' / 'store_profile.yaml')
        self.assertEqual(p.brand_name, 'AquaVerve')
        self.assertFalse(p.scheduled_ad_restore_blocked)
        self.assertTrue(p.scheduled_ad_create_blocked)
        self.assertFalse(p.cro_promote_scheduler_enabled)


class AdRestoreGateSchedulerTests(unittest.TestCase):
    def _run(self, profile):
        with (
            patch.object(scheduler_daemon, '_task_succeeded_today', return_value=False),
            patch.object(scheduler_daemon, 'get_store_profile', return_value=profile),
            patch.object(scheduler_daemon, 'update_health') as health,
            patch.object(scheduler_daemon, 'run_task') as run_task,
        ):
            restore = scheduler_daemon.task_ad_restore()
            enroll = scheduler_daemon.task_ads_enroll()
        return restore, enroll, health, run_task

    def test_main_with_ad_restore_flag_runs_restore_skips_enroll(self):
        _, enroll, health, run_task = self._run(_profile(scheduler_enable_ad_restore=True))
        self.assertEqual(run_task.call_count, 1)
        self.assertEqual(run_task.call_args.args[0], 'ad_restore')
        cmd = run_task.call_args.args[1]
        self.assertTrue(cmd[0].endswith('ad_restore_audit.py'))
        self.assertIn('--apply', cmd)
        self.assertEqual(enroll, (True, scheduler_daemon.MAIN_AD_CREATE_SKIP_MESSAGE))
        self.assertEqual([c.args[0] for c in health.call_args_list], ['ads_enroll'])

    def test_unreadable_profile_fails_closed(self):
        with patch.object(scheduler_daemon, 'get_store_profile', side_effect=RuntimeError('x')):
            self.assertTrue(scheduler_daemon._main_scheduled_ad_restore_blocked())


if __name__ == '__main__':
    unittest.main()
