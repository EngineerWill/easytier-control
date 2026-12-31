"""Do not let the isolated supervisor leave stale RPC listeners during an update."""

import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "lab"), str(ROOT / "deploy")]
import linux  # noqa: E402


@unittest.skipUnless(sys.platform == "linux", "Linux namespace harness")
class LabShutdownTests(unittest.TestCase):
    def test_shutdown_reaps_only_the_test_service_group(self):
        # Even on an expired stop timeout, only this supervisor's private group is signalled.
        proc = Mock(pid=42)
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("test", 60), 0]
        with patch.object(linux, "os") as system:
            system.getpid.return_value = 1
            system.getpgrp.return_value = 1
            system.waitpid.side_effect = [(43, 0), ChildProcessError()]
            linux.Node._stop_service(proc)
            proc.terminate.assert_called_once_with()
            self.assertEqual(proc.wait.call_args_list, [call(timeout=60), call(timeout=5)])
            system.killpg.assert_called_once_with(42, signal.SIGKILL)
            self.assertEqual(system.waitpid.call_args_list, [call(-42, system.WNOHANG)] * 2)

    def test_rejects_non_isolated_or_shared_groups_before_signalling(self):
        with patch.object(linux, "os") as system:
            for parent, own, child in ((42, 42, 77), (1, 1, 1), (1, 7, 7)):
                proc = Mock(pid=child)
                system.getpid.return_value = parent
                system.getpgrp.return_value = own
                with self.assertRaises(RuntimeError):
                    linux.Node._stop_service(proc)
                proc.terminate.assert_not_called()
            system.killpg.assert_not_called()
