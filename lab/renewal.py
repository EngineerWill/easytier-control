"""Annual management-grant rotation. No host service or scheduled task is installed.

The single-writer authority and the client tick run in the isolated test harness.
The caller supplies an authenticated transport and the platform's reconnect hook.
"""

import json
import os
import secrets
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

DAY = 86400
VALIDITY = 365 * DAY
WINDOW = 60 * DAY
RETRIES = (300, 900, 3600, 21600)


class Refused(Exception):
    """Existing device authorization is absent. Only manual enrollment may restore it."""


class Retry(Exception):
    """A connection or a confirmation was interrupted."""


def save(path: Path, payload: dict):
    """Replace a file inside the private per-process test directory."""
    with tempfile.NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as out:
        tmp = Path(out.name)
        try:
            json.dump(payload, out)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Grant:
    credential_id: str
    expiry_unix: int
    credential_secret: str = field(repr=False)


def issue(cli, name, group, ttl=VALIDITY):
    # Recreating an existing ID returns its original key and expiry in v2.7.2.
    data = cli(
        "generate",
        "--ttl",
        str(ttl),
        "--credential-id",
        name,
        "--groups",
        group,
        "--reusable",
        "false",
    )
    if not data or data.get("credential_id") != name or not data.get("credential_secret"):
        raise Retry("issuance not acknowledged")
    return Grant(name, int(data["expiry_unix"]), data["credential_secret"])


@dataclass
class Record:
    identity: str
    address: str | None
    group: str
    active: str
    pending: str = ""
    retiring: str = ""
    enabled: bool = True


class Authority:
    """One server-side device record. Neither certificate nor IP comes from request JSON."""

    def __init__(self, cli, path, initial=None, clock=time.time):
        self.cli = cli
        self.path = Path(path)
        self.clock = clock
        if self.path.exists():
            self.record = Record(**json.loads(self.path.read_text(encoding="utf-8")))
        elif initial is not None:
            self.record = initial
            self.persist()
        else:
            raise Refused("unknown management device")

    def persist(self):
        save(self.path, asdict(self.record))

    def live(self):
        return {
            x["credential_id"]: x
            for x in self.cli("list").get("credentials", [])
            if int(x["expiry_unix"]) > int(self.clock())
        }

    def connected(self, key):
        rows = self.cli("peers").get("credentials", [])
        peers = [p for row in rows if row["credential_id"] == key for p in row.get("peers", [])]
        return len(peers) == 1 and (
            not self.record.address or peers[0].get("ipv4") == self.record.address
        )

    def retire(self, key):
        if key and key in self.live():
            result = self.cli("revoke", key)
            if not result or not result.get("success") or key in self.live():
                raise Retry("old grant cleanup not acknowledged")

    def cleanup(self):
        r = self.record
        if r.retiring:
            self.retire(r.retiring)
            r.retiring = ""
            self.persist()

    def disable(self):
        r = self.record
        r.enabled = False
        self.persist()
        for key in [r.active, r.pending, r.retiring]:
            self.retire(key)

    def request(self, identity, address, action, claimed):
        r = self.record
        if not r.enabled or not identity or identity != r.identity or r.address != address:
            raise Refused("device identity or policy rejected")
        self.cleanup()
        available = self.live()
        if r.active not in available:
            # Never restore a revoked grant through a pending rotation.
            self.disable()
            raise Refused("grant expired or revoked")
        if action == "confirm" and claimed == r.active:
            if not self.connected(claimed):
                raise Retry("not connected")
            return {"state": "confirmed"}
        if action == "confirm" and claimed and claimed == r.pending:
            if claimed not in available or not self.connected(claimed):
                raise Retry("new grant is not online yet")
            # Journal the decision first; a lost reply can be retried after a restart.
            r.retiring, r.active, r.pending = r.active, r.pending, ""
            self.persist()
            self.cleanup()
            return {"state": "confirmed"}
        if action not in ("check", "abort") or claimed != r.active:
            raise Refused("grant does not belong to this device")
        if not self.connected(claimed):
            raise Retry("current grant is not online")
        if action == "abort":
            if r.pending:
                self.retire(r.pending)
                r.pending = ""
                self.persist()
            return {"state": "cancelled"}
        old = available[claimed]
        if int(old["expiry_unix"]) - int(self.clock()) > WINDOW:
            return {"state": "unchanged", "expiry_unix": old["expiry_unix"]}
        if (
            sorted(old.get("groups", [])) != [r.group]
            or old.get("reusable", True)
            or old.get("allow_relay")
            or old.get("allowed_proxy_cidrs")
        ):
            raise Refused("grant permissions differ from enrollment")
        if not r.pending:
            r.pending = "rotate-" + secrets.token_hex(16)
            self.persist()
        candidate = issue(self.cli, r.pending, r.group)
        if candidate.expiry_unix <= int(old["expiry_unix"]) or candidate.credential_id == claimed:
            raise Retry("replacement cannot extend the lease")
        return {"state": "offered", "grant": asdict(candidate)}


class Agent:
    """Client poll called at startup, after reconnect and on the next scheduled check."""

    def __init__(self, path, request, activate, initial=None, clock=time.time):
        self.path = Path(path)
        self.request = request
        self.activate = activate
        self.clock = clock
        if self.path.exists():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        elif initial:
            self.state = {"current": asdict(initial), "phase": "active", "next": 0, "failures": 0}
            self.persist()
        else:
            raise Refused("initial enrollment required")

    @property
    def current(self):
        return Grant(**self.state["current"])

    def persist(self):
        save(self.path, self.state)

    def retry(self):
        n = self.state["failures"]
        self.state["next"] = min(
            int(self.clock()) + RETRIES[min(n, len(RETRIES) - 1)], self.current.expiry_unix
        )
        self.state["failures"] = n + 1
        self.persist()
        return "retry"

    def run(self, stopped):
        """Run on the calling thread until stopped or manual enrollment is required.

        The host supplies a threading.Event (or a simulated clock in tests). Start
        this only after the local management client has loaded self.current.
        """
        while not stopped.is_set():
            if self.tick() == "manual":
                return "manual"
            delay = min(DAY, max(1, self.state["next"] - int(self.clock())))
            if stopped.wait(delay):
                break
        return "stopped"

    def tick(self):
        now = int(self.clock())
        st = self.state
        if now >= self.current.expiry_unix or st["phase"] == "blocked":
            return "manual"
        if now < st["next"]:
            return "waiting"
        if st["phase"] == "active" and self.current.expiry_unix - now > WINDOW:
            st["next"] = min(now + DAY, self.current.expiry_unix - WINDOW)
            self.persist()
            return "not-due"
        try:
            if st["phase"] == "active":
                reply = self.request("check", self.current.credential_id)
                if reply["state"] == "unchanged":
                    st["next"] = now + 3600
                    self.persist()
                    return "not-due"
                candidate = Grant(**reply["grant"])
                if (
                    candidate.expiry_unix <= self.current.expiry_unix
                    or candidate.credential_id == self.current.credential_id
                ):
                    raise Refused("unexpected grant")
                st.update(previous=st["current"], current=asdict(candidate), phase="switch")
                self.persist()
            if st["phase"] == "switch":
                try:
                    self.activate(self.current)
                except (OSError, Retry, TimeoutError, RuntimeError):
                    st.update(current=st.pop("previous"), phase="rollback")
                    self.persist()
                else:
                    st["phase"] = "confirm"
                    self.persist()
            if st["phase"] == "rollback":
                self.activate(self.current)
                st["phase"] = "abort"
                self.persist()
            if st["phase"] == "abort":
                self.request("abort", self.current.credential_id)
                st["phase"] = "active"
                return self.retry()
            if st["phase"] != "confirm":
                raise Refused("invalid device state")
            if self.request("confirm", self.current.credential_id)["state"] != "confirmed":
                raise Retry("missing confirmation")
            st.pop("previous", None)
            st.update(
                phase="active", failures=0, next=min(now + DAY, self.current.expiry_unix - WINDOW)
            )
            self.persist()
            return "renewed"
        except Refused:
            st["phase"] = "blocked"
            self.persist()
            return "manual"
        except (OSError, Retry, TimeoutError, RuntimeError):
            return self.retry()
