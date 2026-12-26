"""Own exactly one nftables table. Never flush or replace the host ruleset."""

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import DESK_PORT, JOIN_PORT, LOOPBACK, Problem, read

TABLE = "et_control_v1"
CHAIN = "et_control_input_v1"


def current():
    output = subprocess.run(
        ["nft", "-j", "list", "tables"], check=True, capture_output=True, text=True
    )
    if not any(
        t.get("table", {}).get("name") == TABLE and t["table"].get("family") == "inet"
        for t in json.loads(output.stdout)["nftables"]
    ):
        return False
    rows = subprocess.run(
        ["nft", "-j", "list", "table", "inet", TABLE], check=True, capture_output=True, text=True
    )
    entries = json.loads(rows.stdout)["nftables"]
    if [item["chain"]["name"] for item in entries if "chain" in item] != [CHAIN]:
        raise Problem("同名防火墙表不属于本项目，停止操作。")
    return True


def rules(settings):
    n = settings["network"]
    common = 'iifname "lo" accept\n'
    if settings["role"] == "server":
        ports = ",".join(str(n[x]) for x in ("HTTPS_PORT", "CONFIG_PORT", "RENEW_PORT"))
        ports += f",{JOIN_PORT},{DESK_PORT}"
        hidden = ",".join([ports, str(LOOPBACK["WEB"]), str(LOOPBACK["RAW"])])
        common += f"""iifname "etctl0" ip daddr {n["MGMT_IP"]} ip saddr {n["MGMT_CIDR"]} tcp dport {{ {ports} }} accept
        iifname "etctl0" ip daddr {n["MGMT_IP"]} icmp type echo-request accept
        tcp dport {{ {hidden} }} reject
        udp dport {{ {hidden} }} drop
        """
    else:
        common += f"""iifname "etctl0" ip saddr {n["MGMT_IP"]} ct state established,related accept
        """
    return f"""table inet {TABLE} {{
    chain {CHAIN} {{
        type filter hook input priority -10; policy accept;
        {common}iifname "etctl0" drop
    }}
}}
"""


def apply(home, remove=False):
    exists = current()
    script = f"delete table inet {TABLE}\n" if exists else ""
    if not remove:
        script += rules(read(Path(home) / "data" / "settings.json"))
    if script:
        for check in (["--check"], []):
            subprocess.run(["nft", *check, "-f", "-"], input=script, text=True, check=True)


if __name__ == "__main__":
    home = Path(sys.argv[1]).resolve()
    if home != Path("/opt/easytier-control") or not (home / ".owner").is_file():
        raise SystemExit(1)
    apply(home)
