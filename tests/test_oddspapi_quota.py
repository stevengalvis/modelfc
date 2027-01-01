"""Network-disconnected provider usage and durable reservation regressions."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from modelfc import corner_prospective as runner
from modelfc import corner_prospective_budget as budget
from modelfc import oddspapi_quota as quota


class QuotaTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.path = self.state / "prospective/control.json"
        self.now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)
        self.env = patch.dict("os.environ", {"ODDSPAPI_API_KEY": "fixture-key"})
        self.env.start()
        self.addCleanup(self.env.stop)
        clock = patch.object(runner, "_now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        runner.initialize_period(self.state, self.now.date(), datetime(2027, 2, 1).date(), 40)
        control = runner._load(self.path)
        control["period"]["reserved"] = 36
        runner._save(self.path, control)
        runner.enroll_production_budget(self.state, 40, 36)

    def payload(self, used=36, **fields):
        subscription = {"subscription_id": "fixture-subscription", "request_count": used,
                        "request_limit": 250, "is_active": True, **fields}
        return {"api_key": "fixture-key", "current_subscription_id": "fixture-subscription",
                "subscriptions": [subscription]}

    def sample(self, used=36):
        return quota.usage(self.payload(used), key="fixture-key", now=self.now)

    def upgrade(self):
        with patch.object(quota, "fetch", side_effect=lambda **_: self.sample()):
            with runner._lock(self.state) as path:
                control = runner._load(path)
                budget.upgrade_policy(path, control, expected_reserved=36, now=self.now, save=runner._save)
        return runner._load(self.path)

    def test_account_is_only_endpoint_and_no_secret_in_storage(self):
        class Response(BytesIO):
            status = 200
        opener = Mock()
        opener.open.return_value = Response(json.dumps(self.payload()).encode())
        sample = quota.fetch(now=self.now, opener=opener)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url.split("?")[0], "https://api.oddspapi.io/v4/account")
        self.assertNotIn("fixture-key", repr(sample))
        for fields in ({"request_limit": 249}, {"is_active": False}, {"request_count": True}):
            with self.assertRaises(quota.QuotaError):
                quota.usage(self.payload(**fields), key="fixture-key", now=self.now)

    def test_policy_upgrade_reconciles_without_reset_and_preserves_old_receipt(self):
        paths = list(self.path.parent.glob("budget-events/*.json"))
        original = {p: p.read_bytes() for p in paths}
        old = runner._load(self.path)
        new = self.upgrade()
        self.assertEqual(new["period"], dict(old["period"], allowance=220))
        self.assertEqual(new["attempts"], old["attempts"])
        self.assertEqual(new["discovery"], old["discovery"])
        self.assertEqual(quota.headroom(new["period"], self.sample(), now=self.now), 184)
        self.assertEqual({p: p.read_bytes() for p in paths}, original)
        self.assertFalse(budget.rollover_if_needed(self.path, new, now=self.now, save=runner._save))

    def test_drift_stale_usage_and_no_refund(self):
        period = self.upgrade()["period"]
        self.assertEqual(quota.headroom(period, self.sample(30), now=self.now), 184)
        with self.assertRaisesRegex(quota.QuotaError, "QUOTA_DRIFT"):
            quota.headroom(period, self.sample(37), now=self.now)
        with self.assertRaisesRegex(quota.QuotaError, "QUOTA_STALE"):
            quota.headroom(period, self.sample(), now=self.now + timedelta(minutes=6))
        self.now += timedelta(seconds=5)
        with patch.object(quota, "fetch", return_value=self.sample(35)):
            with self.assertRaisesRegex(quota.QuotaError, "QUOTA_DRIFT"):
                quota.refresh(self.path, now=self.now, save=runner._save)
        self.assertEqual(runner._load(self.path)["period"]["reserved"], 36)

    def test_rollover_waits_for_confirmed_provider_reset(self):
        control = self.upgrade()
        self.now = datetime(2027, 2, 1, tzinfo=timezone.utc)
        before = self.path.read_bytes()
        with self.assertRaisesRegex(budget.BudgetError, "QUOTA_RESET_UNCONFIRMED"):
            budget.rollover_if_needed(self.path, control, now=self.now, save=runner._save)
        self.assertEqual(self.path.read_bytes(), before)
        with patch.object(quota, "fetch", return_value=self.sample(0)):
            quota.refresh(self.path, now=self.now, save=runner._save)
        self.assertTrue(budget.rollover_if_needed(self.path, control, now=self.now, save=runner._save))
        self.assertEqual(runner._load(self.path)["period"],
                         {"start": "2027-02-01", "end": "2027-03-01", "allowance": 220, "reserved": 0})
        self.assertFalse(budget.rollover_if_needed(self.path, control, now=self.now, save=runner._save))

    def test_provider_nonzero_or_other_subscription_cannot_prove_reset(self):
        control = self.upgrade()
        self.now = datetime(2027, 2, 1, tzinfo=timezone.utc)
        for sample in (self.sample(2), dict(self.sample(0), subscription="b" * 64)):
            with self.subTest(sample=sample):
                runner._save(quota._path(self.path, self.now.date()), sample)
                with self.assertRaisesRegex(budget.BudgetError, "QUOTA_RESET_UNCONFIRMED"):
                    budget.rollover_if_needed(self.path, control, now=self.now, save=runner._save)
                self.assertEqual(runner._load(self.path)["period"]["reserved"], 36)

    def test_concurrent_reservation_cannot_use_stale_ledger_or_exceed_cap(self):
        control = self.upgrade()
        control["period"]["reserved"] = 219
        runner._save(self.path, control)
        with runner._lock(self.state) as path:
            guard = runner._RequestBudgetGuard(path, runner._load(path), {"provider_requests": 0})
            with patch.object(quota, "refresh", return_value=self.sample(219)):
                guard.reserve(1)
            command = ("import sys; from modelfc.corner_prospective import _lock; "
                       "with_lock = _lock(sys.argv[1]); with_lock.__enter__()")
            result = subprocess.run([sys.executable, "-B", "-c", command, str(self.state)],
                                    capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("BUSY", result.stderr)
        with runner._lock(self.state) as path:
            guard = runner._RequestBudgetGuard(path, runner._load(path), {"provider_requests": 0})
            with self.assertRaisesRegex(runner.RunnerError, "REQUEST_BUDGET"):
                guard.reserve(1)
        self.assertEqual(runner._load(self.path)["period"]["reserved"], 220)


class ProspectiveLauncherModeTests(unittest.TestCase):
    def test_launcher_dispatches_each_mode_without_inference_or_network(self):
        path = Path(__file__).resolve().parents[1] / "ops/vps/prospective_launch.py"
        spec = importlib.util.spec_from_file_location("prospective_launch_fixture", path)
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        for args, expected in (
            ([], {"epl_prepare": False, "quota_status": False}),
            (["--epl-prepare"], {"epl_prepare": True, "quota_status": False}),
            (["--quota-status"], {"epl_prepare": False, "quota_status": True}),
        ):
            with self.subTest(args=args), patch.object(sys, "argv", [str(path), *args]), \
                    patch.object(launcher, "launch") as launch:
                launcher.main()
                launch.assert_called_once_with(**expected)
        with patch.object(sys, "argv", [str(path), "--quota-status", "--epl-prepare"]), \
                patch.object(launcher, "launch") as launch:
            with self.assertRaises(SystemExit):
                launcher.main()
            launch.assert_not_called()
