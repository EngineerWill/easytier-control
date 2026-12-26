"""Check-only Windows runs with synthetic SCM, routing and RPC data. No sockets or services."""

import io
import socket
import sys
import tempfile
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "deploy"), str(ROOT / "lab"), str(ROOT)]
import platform_ops as host  # noqa: E402
import setup  # noqa: E402
import windows_preflight as win  # noqa: E402
from config import Problem  # noqa: E402


def endpoint(port, pid, addr="127.0.0.1"):
    return {"LocalAddress": addr, "LocalPort": port, "OwningProcess": pid}


def route(index, dst, origin="Local", hop="0.0.0.0"):
    return {"InterfaceIndex": index, "DestinationPrefix": dst, "Origin": origin, "NextHop": hop}


class WindowsPreflightTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(
            patch.object(sys, "argv", ["setup.py", "client", "--check", "--config", "example"])
        )
        stack.enter_context(patch.object(setup, "WIN", True))
        stack.enter_context(
            patch.object(setup, "requirements", side_effect=AssertionError("would install"))
        )
        stack.enter_context(patch.object(host, "assert_home"))
        self.owned = stack.enter_context(patch.object(host, "owned_service", return_value=True))
        self.pid = stack.enter_context(patch.object(host, "running_pid", return_value=100))
        self.routes = stack.enter_context(patch.object(host, "route_conflicts"))
        self.ports = stack.enter_context(patch.object(host, "check_ports"))
        self.net = {
            "MGMT_CIDR": "10.240.61.0/24",
            "BUSINESS_CIDR": "10.240.62.0/24",
            "mgmt_name": "site",
            "PUBLIC_HOST": "198.18.0.1",
            "MGMT_PORT": 12120,
            "BUSINESS_PORT": 12110,
            "CLIENT_PORT": 12151,
        }
        self.state = {
            "role": "client",
            "network": self.net.copy(),
            "device": "id",
            "ip": "10.240.61.2",
        }
        self.settings = {
            **self.state,
            "network": self.net,
            "name": "test",
            "grant": {"expiry_unix": 10**10},
            "admin": False,
        }
        stack.enter_context(
            patch.object(setup.config, "client", return_value=(self.settings, False))
        )
        stack.enter_context(patch.object(win, "read", return_value=self.state))
        self.data = {
            "cores": [
                {
                    "ProcessId": pid,
                    "ParentProcessId": 100,
                    "ExecutablePath": str(host.HOME / "bin/easytier-core.exe"),
                }
                for pid in (101, 102)
            ],
            "tcp": [
                endpoint(16790, 100),
                endpoint(16788, 101),
                endpoint(16789, 102),
                endpoint(12151, 102, "0.0.0.0"),
            ],
            "udp": [endpoint(12151, 102, "::")],
            "wintun": [33, 18],
            "ips": [],
            "routes": [route(1, "0.0.0.0/0", "Dhcp"), route(8, "172.16.0.0/16")],
        }
        self.rpc = {}
        for index, port, alias, subnet, last in (
            (33, 16788, "etctl0", 61, 2),
            (18, 16789, "et_1", 62, 1),
        ):
            prefix = f"10.240.{subnet}."
            ip = prefix + str(last)
            self.rpc[port] = {"ipv4_addr": ip + "/24"}
            self.data["ips"].append(
                {
                    "InterfaceIndex": index,
                    "InterfaceAlias": alias,
                    "IPAddress": ip,
                    "PrefixLength": 24,
                }
            )
            self.data["routes"].extend(
                route(index, dst) for dst in (prefix + "0/24", ip + "/32", prefix + "255/32")
            )
        self.snapshot = stack.enter_context(patch.object(win, "snapshot", return_value=self.data))
        stack.enter_context(
            patch.object(win, "tool", side_effect=lambda _, port, *_args: self.rpc[port])
        )

    def test_running_client_excludes_only_its_local_routes_and_listeners(self):
        setup.main()
        self.routes.assert_not_called()
        self.ports.assert_called_once_with([])

    def test_same_site_common_package_before_business_approval(self):
        self.rpc[16789] = {}
        self.data["routes"] = [r for r in self.data["routes"] if r["InterfaceIndex"] != 18]
        self.data["tcp"].pop()
        self.data["udp"].clear()
        info = {"settings": self.net.copy(), "expires": 10**10, "offline": False}
        info["network"] = info["settings"].pop("mgmt_name")
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(setup, "REPO", Path(folder)),
            patch.object(sys, "argv", ["setup.py", "client", "--check"]),
            patch.object(setup.join, "site", return_value=info),
        ):
            (Path(folder) / "join.json").touch()
            setup.main()
        self.ports.assert_called_once_with(
            [(12151, socket.SOCK_STREAM, ""), (12151, socket.SOCK_DGRAM, "")]
        )

    def test_first_install_or_stopped_service_checks_all_routes_and_ports(self):
        self.owned.return_value = False
        setup.main()
        self.owned.return_value = True
        self.pid.return_value = 0
        setup.main()
        self.snapshot.assert_not_called()
        self.assertEqual(self.routes.call_count, 2)
        self.assertEqual([len(call.args[0]) for call in self.ports.call_args_list], [5, 5])

    def test_linux_preflight_is_unchanged(self):
        with patch.object(setup, "WIN", False):
            setup.main()
        self.owned.assert_not_called()
        self.routes.assert_called_once_with(self.net)
        self.assertEqual(len(self.ports.call_args.args[0]), 5)

    def test_service_restart_invalidates_snapshot(self):
        self.pid.side_effect = [100, 200]
        with self.assertRaisesRegex(Problem, "服务发生变化"):
            setup.main()

    def test_different_device_site_or_expired_grant_is_rejected(self):
        for changes in (
            {"device": "other"},
            {"network": self.net | {"mgmt_name": "other"}},
            {"grant": {"expiry_unix": 1}},
        ):
            with patch.dict(self.settings, changes), self.assertRaises(Problem):
                setup.main()
        self.snapshot.assert_not_called()

    def test_routes_from_another_adapter_or_manual_routes_still_conflict(self):
        for extra in (
            route(55, "10.240.61.0/24"),
            route(55, "10.240.62.1/32"),
            route(18, "10.240.62.0/24", "NetMgmt"),
            route(33, "10.240.61.0/24", hop="10.240.61.1"),
            route(33, "10.240.61.4/32"),
            route(18, "10.240.62.0/25"),
            route(18, "10.240.0.0/16"),
        ):
            with (
                self.subTest(extra=extra),
                patch.dict(self.data, routes=[*self.data["routes"], extra]),
                self.assertRaisesRegex(Problem, "重叠"),
            ):
                setup.main()

    def test_alias_alone_duplicate_address_and_missing_rpc_are_insufficient(self):
        duplicate = self.data["ips"][0] | {"InterfaceIndex": 55}
        for target, changes in (
            (self.data, {"wintun": [18]}),
            (self.data, {"ips": [*self.data["ips"], duplicate]}),
            (self.data["ips"][0], {"InterfaceAlias": "et_2"}),
            (self.rpc, {16789: {}}),
            (self.rpc, {16788: {"ipv4_addr": "10.240.61.3/24"}}),
        ):
            with patch.dict(target, changes), self.assertRaisesRegex(Problem, "重叠"):
                setup.main()

    def test_foreign_listener_or_unverified_core_rejected(self):
        for target, changes in (
            (self.data["cores"][0], {"ExecutablePath": None}),
            (self.data["cores"][1], {"ExecutablePath": "unrelated/easytier-core.exe"}),
            (self.data["cores"][0], {"ParentProcessId": 999}),
            (self.data["tcp"][0], {"OwningProcess": 999}),
            (self.data, {"udp": [*self.data["udp"], endpoint(12151, 999, "192.168.1.5")]}),
            (self.data, {"tcp": [*self.data["tcp"], endpoint(12151, 101, "::")]}),
        ):
            with patch.dict(target, changes), self.assertRaisesRegex(Problem, "端口"):
                setup.main()
