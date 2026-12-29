"""Deterministic renewal tests; no real time, networks or host credentials."""

import base64
import io
import json
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(root / "lab"), str(root / "deploy")]
import agent as supervisor  # noqa: E402
from renewal import (  # noqa: E402
    DAY,
    RETRIES,
    VALIDITY,
    Agent,
    Authority,
    Record,
    Refused,
    Retry,
    issue,
)


class GrantTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="et-unit-")
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.now = 1800000000
        self.keys = {}
        self.group = "ordinary"
        self.address = "10.100.0.4"
        self.login = "bound-device"
        self.online = "initial"
        self.ephemeral = issue(self.cli, "initial", self.group)
        self.activation_count = 0
        self.broker = Authority(
            self.cli,
            self.base / "registry.json",
            Record(self.login, self.address, self.group, self.online),
            self.clock,
        )
        self.agent = Agent(
            self.base / "active.json", self.call, self.activate, self.ephemeral, self.clock
        )

    def clock(self):
        return self.now

    def cli(self, command, *args):
        if command == "generate":
            options = dict(zip(args[::2], args[1::2], strict=True))
            key = options["--credential-id"]
            self.assertEqual(options["--reusable"], "false")
            return self.keys.setdefault(
                key,
                dict(
                    credential_id=key,
                    credential_secret=secrets.token_hex(8),
                    expiry_unix=self.now + int(options["--ttl"]),
                    groups=[options["--groups"]],
                    reusable=False,
                ),
            )
        if command == "list":
            return {"credentials": list(self.keys.values())}
        if command == "peers":
            return {
                "credentials": [{"credential_id": self.online, "peers": [{"ipv4": self.address}]}]
            }
        if command == "revoke":
            return {"success": bool(self.keys.pop(args[0], None))}
        raise AssertionError(command)

    def call(self, action, key):
        return self.broker.request(self.login, self.address, action, key)

    def activate(self, grant):
        self.activation_count += 1
        self.assertIn("initial", self.keys)
        self.assertIn(grant.credential_id, self.keys)
        self.online = grant.credential_id

    def reload(self):
        self.broker = Authority(self.cli, self.base / "registry.json", clock=self.clock)
        self.agent = Agent(self.base / "active.json", self.call, self.activate, clock=self.clock)

    def test_365_and_60_boundary(self):
        self.assertEqual(self.ephemeral.expiry_unix - self.now, 365 * DAY)
        self.assertEqual(self.agent.tick(), "not-due")
        self.now += 305 * DAY - 1
        self.assertEqual(self.agent.tick(), "not-due")
        self.assertEqual(self.agent.state["next"], self.now + 1)
        self.assertEqual(self.call("check", "initial")["state"], "unchanged")
        self.now += 1
        self.assertEqual(self.agent.tick(), "renewed")
        self.assertNotIn("initial", self.keys)
        self.assertEqual(self.agent.current.expiry_unix - self.now, VALIDITY)
        self.assertNotIn(
            self.agent.current.credential_secret, (self.base / "registry.json").read_text()
        )
        self.assertNotIn(self.ephemeral.credential_secret, (self.base / "active.json").read_text())
        self.assertNotIn(self.agent.current.credential_secret, repr(self.agent.current))
        self.assertEqual(self.agent.tick(), "waiting")
        self.assertEqual(self.activation_count, 1)

    def test_background_policy_over_two_years(self):
        activation_dates = []

        def connect(grant):
            self.online = grant.credential_id
            activation_dates.append(self.now)

        self.agent.activate = connect
        start = self.now

        class SimulatedStop:
            def is_set(event):
                return self.now >= start + 730 * DAY

            def wait(event, delay):
                self.assertGreater(delay, 0)
                self.assertLessEqual(delay, DAY)
                self.now += delay
                return event.is_set()

        # Keep real writes and atomic replaces. The simulated calendar does not
        # require waiting on hundreds of physical disk flushes in WSL.
        with patch("config.os.fsync"):
            self.assertEqual(self.agent.run(SimulatedStop()), "stopped")
        self.assertEqual(activation_dates, [start + 305 * DAY, start + 610 * DAY])
        self.assertEqual(list(self.keys), [self.agent.current.credential_id])

    def test_agent_exits_if_offline_beyond_expiry(self):
        import threading

        self.now += VALIDITY + DAY
        self.assertEqual(self.agent.run(threading.Event()), "manual")
        self.assertEqual(self.activation_count, 0)

    def test_lost_confirmation_restarts_both_processes(self):
        self.now += 306 * DAY

        def lose_ack(action, key):
            response = self.call(action, key)
            if action == "confirm":
                raise OSError("lost reply")
            return response

        self.agent.request = lose_ack
        self.assertEqual(self.agent.tick(), "retry")
        self.assertNotIn("initial", self.keys)
        self.reload()
        self.now += RETRIES[0]
        self.assertEqual(self.agent.tick(), "renewed")
        self.assertEqual(self.activation_count, 1)
        self.assertEqual(len(self.keys), 1)

    def test_offline_backoff_and_resume(self):
        self.now += 306 * DAY
        self.agent.request = lambda *a: (_ for _ in ()).throw(TimeoutError())
        for delay in (300, 900, 3600, 21600, 21600):
            self.assertEqual(self.agent.tick(), "retry")
            self.assertEqual(self.agent.state["next"] - self.now, delay)
            self.assertEqual(self.agent.tick(), "waiting")
            self.now += delay
        self.assertEqual(self.online, "initial")
        self.reload()
        self.assertEqual(self.agent.tick(), "renewed")

    def test_interrupted_renewal_response_keeps_running_with_the_old_identity(self):
        self.now += 306 * DAY
        runtime = supervisor.Runtime.__new__(supervisor.Runtime)
        runtime.ip = "10.100.0.1"
        runtime.cfg = {"RENEW_PORT": 19443}
        runtime.tls = MagicMock()
        link = runtime.tls.wrap_socket.return_value.__enter__.return_value
        self.agent.request = runtime.exchange
        with patch.object(supervisor.socket, "create_connection"):
            for data in (
                b'{"state":"offered"',
                b'{"state":"offered","grant":{}}\n',
                b'{"state":"other"}\n',
                b'{"state":"confirmed"}\n',
                b"[]\n",
                b"{}\n",
            ):
                with self.subTest(data=data):
                    link.makefile.return_value = io.BytesIO(data)
                    self.assertEqual(self.agent.tick(), "retry")
                    self.assertEqual(self.agent.state["phase"], "active")
                    self.assertEqual(self.agent.current, self.ephemeral)
                    self.assertEqual(self.activation_count, 0)
                    self.now = self.agent.state["next"]
            link.makefile.return_value = io.BytesIO(b'{"state":"denied"}\n')
            self.assertEqual(self.agent.tick(), "manual")

    def test_renewal_transport_accepts_matching_complete_replies_only(self):
        grant = dict(
            credential_id="rotate-" + "a" * 32,
            credential_secret=base64.b64encode(b"a" * 32).decode(),
            expiry_unix=self.now + VALIDITY,
        )
        for action, reply in (
            ("check", {"state": "offered", "grant": grant}),
            ("check", {"state": "unchanged"}),
            ("confirm", {"state": "confirmed"}),
            ("abort", {"state": "cancelled"}),
        ):
            raw = json.dumps(reply).encode()
            self.assertEqual(supervisor._renewal_reply(action, raw + b"\n"), reply)
            with self.assertRaises(Retry):
                supervisor._renewal_reply(action, raw)

    def test_offline_past_expiry_requires_manual_enrollment(self):
        self.now += VALIDITY
        self.assertEqual(self.agent.tick(), "manual")
        self.assertRaises(Refused, self.call, "check", "initial")
        self.assertFalse(self.broker.live())

    def test_invalid_identity_or_address(self):
        self.now += 306 * DAY
        for identity, addr in [("another", self.address), (self.login, "10.100.0.17")]:
            self.assertRaises(Refused, self.broker.request, identity, addr, "check", "initial")
        self.assertEqual(list(self.keys), ["initial"])

    def test_connection_must_match_grant(self):
        self.now += 306 * DAY
        self.online = "unrelated"
        self.assertEqual(self.agent.tick(), "retry")
        self.assertEqual(list(self.keys), ["initial"])

    def test_duplicate_offer_and_disabled_device(self):
        self.now += 306 * DAY
        first = self.call("check", "initial")
        self.reload()
        second = self.call("check", "initial")
        self.assertEqual(first["grant"]["credential_id"], second["grant"]["credential_id"])
        self.broker.disable()
        self.reload()
        self.assertEqual(self.agent.tick(), "manual")
        self.assertFalse(self.keys)

    def test_removed_grant_cannot_be_recreated(self):
        self.now += 306 * DAY
        self.call("check", "initial")
        del self.keys["initial"]
        self.assertEqual(self.agent.tick(), "manual")
        self.assertFalse(self.keys)

    def test_failed_activation_undoes_offer(self):
        self.now += 306 * DAY

        def reject(g):
            if g.credential_id != "initial":
                raise Retry("reject simulated handshake")
            self.online = "initial"

        self.agent.activate = reject
        self.assertEqual(self.agent.tick(), "retry")
        self.assertEqual(self.online, "initial")
        self.assertEqual(list(self.keys), ["initial"])
        self.reload()
        self.now += RETRIES[0]
        self.assertEqual(self.agent.tick(), "renewed")

    def test_permission_change_needs_review(self):
        self.now += 306 * DAY
        self.keys["initial"]["groups"] = ["admins"]
        self.assertEqual(self.agent.tick(), "manual")
        self.assertEqual(list(self.keys), ["initial"])

    def test_revoke_failure_reconciles_after_restart(self):
        self.now += 306 * DAY

        def failing(cmd, *args):
            if cmd == "revoke":
                raise OSError("temporary RPC outage")
            return self.cli(cmd, *args)

        self.broker.cli = failing
        self.assertEqual(self.agent.tick(), "retry")
        self.reload()
        self.now += RETRIES[0]
        self.assertEqual(self.agent.tick(), "renewed")
        self.assertNotIn("initial", self.keys)
        self.assertEqual(self.activation_count, 1)


if __name__ == "__main__":
    unittest.main()
