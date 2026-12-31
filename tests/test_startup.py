"""Exercise the supervisor's startup deadlines without sockets or system services."""

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import agent  # noqa: E402


class ServerStartupTests(unittest.TestCase):
    def setUp(self):
        runtime = self.runtime = agent.Runtime.__new__(agent.Runtime)
        runtime.cfg = {"MGMT_PORT": 12120, "BUSINESS_PORT": 12110}
        runtime.stop = Mock()
        runtime.stop.is_set.return_value = False
        runtime.bin = Path("unused")
        runtime.retry = {}
        runtime.jobs = {}
        for name in ("mgmt", "biz", "web"):
            job = runtime.jobs[name] = Mock()
            job.poll.return_value = None
            setattr(runtime, name, Mock())
        self.now = 100
        runtime.stop.wait.side_effect = self.advance
        self.enter_patch("time.monotonic", side_effect=lambda: self.now)
        self.listener = self.enter_patch("ready", return_value=True)
        self.rpc = self.enter_patch("tool", return_value=[{"cost": "Local"}])
        self.enter_patch("log")

    def enter_patch(self, name, **options):
        ctx = patch("agent." + name, **options)
        self.addCleanup(ctx.stop)
        return ctx.start()

    def advance(self, seconds):
        self.now += seconds

    def test_transient_failure_restarts_only_the_exited_process(self):
        job = self.runtime.jobs["web"]
        job.poll.return_value = 1
        self.runtime.retry["web"] = self.now + 5
        self.runtime.web.side_effect = lambda: setattr(job.poll, "return_value", None)
        self.runtime.wait_server()
        self.assertGreaterEqual(self.now, 105)
        self.runtime.web.assert_called_once()
        self.runtime.biz.assert_not_called()
        self.runtime.mgmt.assert_not_called()

    def test_repeated_exit_is_bounded_and_identifies_the_component(self):
        self.runtime.jobs["biz"].poll.return_value = 7
        with self.assertRaisesRegex(agent.Problem, "业务.*7"):
            self.runtime.wait_server()
        self.runtime.biz.assert_called_once()
        self.rpc.assert_not_called()

    def test_existing_site_can_serve_recovery_page_without_reporting_full_health(self):
        self.runtime.server = True
        self.runtime.jobs["biz"].poll.return_value = 7
        self.listener.side_effect = lambda port: port != 12110
        self.runtime.wait_server(established=True)
        self.runtime.biz.assert_not_called()
        self.assertFalse(self.runtime.health())
        self.assertEqual(self.rpc.call_count, 1)

    def test_timeout_reports_the_unavailable_listener(self):
        self.listener.side_effect = lambda port: port != 12110
        with self.assertRaisesRegex(agent.Problem, "业务.*12110"):
            self.runtime.wait_server()
        self.assertLess(self.now, 200)
        self.rpc.assert_not_called()

    def test_rpc_error_is_sanitized_and_retried(self):
        self.rpc.side_effect = agent.Retry("private details")
        with self.assertRaisesRegex(agent.Problem, "管理.*16788") as failure:
            self.runtime.wait_server()
        self.assertNotIn("private details", str(failure.exception))
        self.assertGreater(self.rpc.call_count, 1)

    def test_web_bootstrap_timeout_never_replays_an_uncertain_write(self):
        self.runtime.data = MagicMock()
        self.runtime.data.__truediv__.return_value.exists.return_value = False
        web = self.enter_patch("Web", create=True).return_value
        web.bootstrap.side_effect = TimeoutError("private details")
        with self.assertRaisesRegex(agent.Problem, "Web API.*超时") as failure:
            self.runtime.prepare_server()
        web.bootstrap.assert_called_once_with(self.runtime.cfg)
        self.assertNotIn("private details", str(failure.exception))

    def test_stop_never_relaunches_a_child(self):
        self.runtime.stop.is_set.return_value = True
        self.runtime.jobs["mgmt"].poll.return_value = 1
        with self.assertRaises(InterruptedError):
            self.runtime.wait_server()
        self.runtime.mgmt.assert_not_called()
        self.listener.assert_not_called()
