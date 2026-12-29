"""Headless keyboard tests for the SSH console, no live service or SSH session."""

# ruff: noqa: E402
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, call, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab")]
import authority
import terminal
from config import Problem, save


class TerminalTests(TestCase):
    def setUp(self):
        self.win, self.app, curses = Mock(), Mock(), Mock()
        self.win.getmaxyx.return_value = 24, 80
        curses.has_colors.return_value = False
        curses.A_REVERSE, curses.A_BOLD = 1, 2
        self.rows = [
            dict(
                id="a" * 32,
                name="office-12345678",
                label="办公室",
                code="A123F123",
                state="pending",
                platform="Linux",
                created=10,
                expires=900,
                updated=12,
            ),
            dict(
                id="b" * 32,
                name="office-87654321",
                label="办公室",
                code="12342222",
                state="pending",
                platform="Linux",
                created=10,
                expires=900,
                updated=12,
            ),
        ]
        self.app.network = dict(MGMT_CIDR="10.240.61.0/24", BUSINESS_CIDR="10.240.62.0/24")
        self.app.queue.return_value = dict(
            rows=self.rows, paused=False, host="test", sha256="f" * 64, expires=900, now=30
        )
        self.app.devices.return_value = dict(
            warnings=[],
            unmatched=[],
            devices=[
                dict(
                    name="admin-pc",
                    ip="10.240.61.2",
                    business_ip=None,
                    online=True,
                    admin=True,
                    registered=True,
                    member=False,
                    business_online=None,
                    enabled=True,
                )
            ],
        )
        self.app.decide.return_value = self.app.device.return_value = (
            self.app.rotate.return_value
        ) = "成功"
        self.screen = terminal.Screen(self.win, self.app, curses)

    def keys(self, *keys):
        self.win.get_wch.side_effect = iter(keys)
        self.screen.loop()

    def test_queue_keys_and_cancel(self):
        self.keys(*"ja12342222\nd\x1bq")
        self.app.decide.assert_called_once_with(self.rows[1], True, "12342222")
        self.assertIn(call(-1), self.win.timeout.call_args_list)

    def test_selection_survives_newer_request_and_search(self):
        self.screen.load()
        original = self.screen.rows[0]
        self.rows.reverse()
        self.screen.load()
        self.assertIs(self.screen.rows[self.screen.index], original)
        self.keys(*"2/1234 2222\nd12342222\nq")
        self.app.decide.assert_called_once_with(self.rows[0], False, "12342222")

    def test_paused_or_read_error_cannot_use_cached_selection(self):
        self.app.queue.return_value["paused"] = True
        self.keys(*"aq")
        self.app.decide.assert_not_called()
        self.app.queue.side_effect = Problem("停止")
        self.screen.load()
        self.assertFalse(self.screen.rows)
        self.assertFalse(self.screen.data)
        self.assertEqual(self.screen.load_error, "停止")
        self.app.queue.side_effect = None
        self.screen.load()
        self.assertEqual(self.screen.load_error, "")

    def test_empty_filter_wrong_confirmation_and_invalid_role_are_explained(self):
        self.keys(*"/absent\naq")
        self.assertIn("没有可操作", self.screen.message)
        self.keys(*"3wother\nq")
        self.assertIn("标识不匹配", self.screen.message)
        self.keys(*"3nnewdevice\nother\nq")
        self.assertIn("角色须输入", self.screen.message)
        self.app.device.assert_not_called()
        self.app.decide.assert_not_called()

    def test_history_is_not_current_access_and_expired_package_has_recovery_hint(self):
        self.rows[1]["state"] = "active"
        self.app.queue.return_value["now"] = 900
        self.keys(*"24q")
        lines = "\n".join(call.args[2] for call in self.win.addstr.call_args_list)
        self.assertIn("已完成入网", lines)
        self.assertIn("当前权限和 IP 见 3", lines)
        self.assertIn("通用包已过期", lines)
        self.app.rotate.assert_not_called()

    def test_manual_device_commands_require_explicit_confirmation(self):
        self.keys(*"3awrong\n\x1bwother\nx\x1ba10.240.62.5\nadmin-pc\nq")
        self.app.device.assert_called_once_with("approve", "admin-pc", ip="10.240.62.5")
        self.app.decide.assert_not_called()
        lines = "\n".join(call.args[2] for call in self.win.addstr.call_args_list)
        self.assertIn("admin-pc   业务网 10.240.62.0/24", lines)
        self.assertIn("凭据吊销后无法恢复", lines)

    def test_repair_is_separate_from_rotation(self):
        self.app.packages.return_value = ({}, [Path("EasyTier-Admin-one.zip")])
        self.keys(*"4bq")
        self.app.packages.assert_called_once_with()
        self.app.rotate.assert_not_called()
        self.app.device.assert_not_called()

    def test_package_verify_and_rotate(self):
        self.app.package.return_value = dict(path="/tmp/new.zip")
        self.keys(*"4e\nt\x1btROTATE\nq")
        self.app.package.assert_called_once_with("")
        self.app.rotate.assert_called_once_with("ROTATE")

    def test_narrow_screens_no_blind_action(self):
        self.win.getmaxyx.return_value = 10, 36
        self.keys(*"a3xq")
        self.app.decide.assert_not_called()
        self.app.device.assert_not_called()
        self.assertEqual(terminal.fit("设备界面", 5), "设备 ")
        self.assertNotIn("\x1b", terminal.fit("a\x1b[mb", 9))

    def test_busy_business_address_is_rejected_before_grant(self):
        from tempfile import TemporaryDirectory
        from uuid import uuid4

        with TemporaryDirectory() as path:
            data = Path(path)
            folder = data / "devices/admin-pc"
            folder.mkdir(parents=True)
            uid = str(uuid4())
            save(folder / "identity.json", dict(id=uid))
            save(folder / "authority.json", dict(enabled=True))
            save(data / "secrets.json", {})
            save(data / "settings.json", dict(network=self.app.network))
            save(data / "business.json", dict(network_id=str(uuid4())))
            web = authority.Web(data)
            api = Mock(
                side_effect=[
                    dict(machines=[dict(info=dict(machine_id=uid))]),
                    dict(members=[dict(device_id=str(uuid4()), allocated_ipv4="10.240.62.8")]),
                ]
            )
            with patch.object(web, "login"), patch.object(web, "api", api):
                with self.assertRaisesRegex(Problem, "其他设备"):
                    web.approve("admin-pc", "10.240.62.8")
            self.assertEqual([c.args[0] for c in api.call_args_list], ["GET", "GET"])
