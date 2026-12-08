"""Manual L3 forwarding flows for the 07c rerun (chart 07 — ONOS outage).

Why: the intent-deploy path (deployer POST /deploy) is blocked by a pre-existing
deployer bug — classes/onos.py maps the group to the NETWORK address
192.168.0.0/24 while services/cdn_qoe.py only maps the HOST 192.168.0.2 — and
application code must not be changed for this measurement. These flows are the
experimenter-installed replacement, via ONOS REST (v1), appId
org.onosproject.rest.

Path (measured topology, 2 hops): cl0 --(s3 port 3 "s3cl0")-- s3 --(s3:1 s3s1
<-> s1:2 s1s3)-- s1 --(s1:1 s1s0 <-> s0:1 s0s1)-- s0 --(s0 port 3 "s0ds0")-- ds0

6 permanent IPv4 rules (3 forward to 192.168.0.1, 3 reverse to 192.168.0.2),
each: IN_PORT + ETH_TYPE 0x0800 + IPV4_DST -> OUTPUT. ARP is NOT forwarded by
these rules: the hosts get static ARP entries (done outside this script) so
iperf does not depend on ONOS proxyarp during the outage.

Modes:
  --install   verify topology names/links, POST the 6 rules, record assigned
              flow IDs to output/results/07_outage/manual_flows.json
  --verify    list flows with appId org.onosproject.rest per device
  --remove    DELETE the recorded flows by ID (falls back to per-device bulk
              delete by appId), then verify none remain

Run WITHOUT sudo (ONOS REST on localhost:8181):
  python3 _manual_flows.py --install
"""
import json
import os
import sys
import time
from datetime import datetime, timezone

import requests

ONOS = "http://localhost:8181"
AUTH = ("onos", "rocks")
APP_ID = "org.onosproject.rest"
CL0_IP = "192.168.0.2"   # host cl0  (iface cl0s3, attaches to s3 port 3)
DS0_IP = "192.168.0.1"   # host ds0  (iface ds0s0, attaches to s0 port 3)

RESULTS = os.path.join(os.path.dirname(__file__), "output", "results",
                       "07_outage", "manual_flows.json")

# (device, in_port, out_port, dst_ip, note)
RULES = [
    # forward: cl0 -> ds0 (dst 192.168.0.1)
    ("of:0000000000000004", 3, 1, f"{DS0_IP}/32", "s3: cl0 -> s1"),
    ("of:0000000000000002", 2, 1, f"{DS0_IP}/32", "s1: s3 -> s0"),
    ("of:0000000000000001", 1, 3, f"{DS0_IP}/32", "s0: s1 -> ds0"),
    # reverse: ds0 -> cl0 (dst 192.168.0.2)
    ("of:0000000000000001", 3, 1, f"{CL0_IP}/32", "s0: ds0 -> s1"),
    ("of:0000000000000002", 1, 2, f"{CL0_IP}/32", "s1: s0 -> s3"),
    ("of:0000000000000004", 1, 3, f"{CL0_IP}/32", "s3: s1 -> cl0"),
]

# expected port names per (device, port) — abort if the live topology differs
EXPECTED_PORTS = {
    ("of:0000000000000004", 3): "s3cl0",
    ("of:0000000000000004", 1): "s3s1",
    ("of:0000000000000002", 2): "s1s3",
    ("of:0000000000000002", 1): "s1s0",
    ("of:0000000000000001", 1): "s0s1",
    ("of:0000000000000001", 3): "s0ds0",
}
# expected ACTIVE direct links on the path
EXPECTED_LINKS = [
    (("of:0000000000000004", "1"), ("of:0000000000000002", "2")),  # s3-s1
    (("of:0000000000000002", "1"), ("of:0000000000000001", "1")),  # s1-s0
]


def _get(path):
    r = requests.get(f"{ONOS}{path}", auth=AUTH, timeout=10)
    r.raise_for_status()
    return r.json()


def verify_topology():
    """Fail loudly if the live topology is not the expected 4-switch square."""
    for (dev, port), name in EXPECTED_PORTS.items():
        ports = _get(f"/onos/v1/devices/{dev}/ports").get("ports", [])
        match = [p for p in ports if str(p["port"]) == str(port)]
        live = match[0].get("annotations", {}).get("portName", "?") if match else "(absent)"
        if live != name:
            raise RuntimeError(f"topology mismatch: {dev} port {port} is "
                               f"'{live}', expected '{name}'")
    links = _get("/onos/v1/links").get("links", [])
    direct = set()
    for l in links:
        if l["type"] == "DIRECT" and l["state"] == "ACTIVE":
            a, b = (l["src"]["device"], l["src"]["port"]), (l["dst"]["device"], l["dst"]["port"])
            direct.add((a, b)); direct.add((b, a))
    for a, b in EXPECTED_LINKS:
        if (a, b) not in direct:
            raise RuntimeError(f"link {a} <-> {b} not ACTIVE")
    print("topology OK: port names and path links verified")


def rule_body(dev, in_port, out_port, dst_ip):
    return {
        "priority": 400,
        "timeout": 0,
        "isPermanent": True,
        "deviceId": dev,
        "treatment": {"instructions": [{"type": "OUTPUT", "port": str(out_port)}]},
        "selector": {"criteria": [
            {"type": "IN_PORT", "port": str(in_port)},
            {"type": "ETH_TYPE", "ethType": "0x0800"},
            {"type": "IPV4_DST", "ip": dst_ip},
        ]},
    }


def our_flows(dev):
    flows = _get(f"/onos/v1/flows/{dev}").get("flows", [])
    return [f for f in flows if f.get("appId") == APP_ID]


def install():
    verify_topology()
    existing = [f for dev in {r[0] for r in RULES} for f in our_flows(dev)]
    if existing:
        raise RuntimeError(f"{len(existing)} flows with appId {APP_ID} already "
                           "present — run --remove first")
    recorded = []
    for dev, in_port, out_port, dst_ip, note in RULES:
        body = rule_body(dev, in_port, out_port, dst_ip)
        r = requests.post(f"{ONOS}/onos/v1/flows/{dev}",
                          params={"appId": APP_ID}, json=body,
                          auth=AUTH, timeout=15)
        if r.status_code not in (200, 201):
            raise RuntimeError(f"POST flow {note} failed: {r.status_code} {r.text[:200]}")
        time.sleep(0.3)
        # find the assigned ID by matching our selector/priority
        match = [f for f in our_flows(dev)
                 if f["priority"] == 400
                 and any(c.get("type") == "IPV4_DST" and c.get("ip") == dst_ip
                         for c in f.get("selector", {}).get("criteria", []))]
        if not match:
            raise RuntimeError(f"flow {note} not found via GET after POST")
        f = match[0]
        recorded.append({"device": dev, "flow_id": f["id"], "state": f.get("state"),
                         "in_port": in_port, "out_port": out_port,
                         "dst": dst_ip, "note": note})
        print(f"  installed {note}: id={f['id']} state={f.get('state')}")
    os.makedirs(os.path.dirname(RESULTS), exist_ok=True)
    with open(RESULTS, "w") as f:
        json.dump({"installed_at": datetime.now(timezone.utc).isoformat(),
                   "app_id": APP_ID, "priority": 400,
                   "flows": recorded}, f, indent=2)
    print(f"recorded {len(recorded)} flow IDs -> {RESULTS}")


def remove():
    """Remove ALL flows with our appId and priority — queried live from ONOS,
    not only from the recorded IDs (robust to ONOS restarts re-numbering)."""
    devs = {r[0] for r in RULES}
    if os.path.exists(RESULTS):
        with open(RESULTS) as f:
            try:
                devs |= {fl["device"] for fl in json.load(f).get("flows", [])}
            except Exception:
                pass
    removed = 0
    for dev in sorted(devs):
        for f in our_flows(dev):
            if f.get("priority") != 400:
                continue
            r = requests.delete(f"{ONOS}/onos/v1/flows/{dev}/{f['id']}",
                                params={"appId": APP_ID}, auth=AUTH, timeout=15)
            print(f"  DELETE {dev}/{f['id']}: {r.status_code}")
            removed += 1
    time.sleep(2)
    # fallback: bulk-delete anything left with our appId
    for dev in sorted(devs):
        left = [f for f in our_flows(dev) if f.get("priority") == 400]
        if left:
            print(f"  fallback bulk delete on {dev} ({len(left)} left)")
            requests.delete(f"{ONOS}/onos/v1/flows/{dev}",
                            params={"appId": APP_ID}, auth=AUTH, timeout=15)
    time.sleep(2)
    remaining = [f for dev in devs for f in our_flows(dev)
                 if f.get("priority") == 400]
    if remaining:
        raise RuntimeError(f"{len(remaining)} flows with appId {APP_ID} "
                           "priority 400 remain")
    print(f"all manual flows removed ({removed} deleted) and verified gone")


def verify():
    total = 0
    for dev in sorted({r[0] for r in RULES}):
        flows = our_flows(dev)
        total += len(flows)
        for f in flows:
            print(f"  {dev} id={f['id']} state={f.get('state')} "
                  f"pkts={f.get('packets')} bytes={f.get('bytes')}")
    print(f"total flows with appId {APP_ID}: {total}")


def ensure():
    """Idempotent: if exactly 6 of our flows are ADDED, no-op; otherwise
    remove leftovers and (re)install. Used at the start of every 07c rep and
    right after ONOS returns (ONOS 2.5 wipes third-party flows on reconcile —
    verified by the survival test 2026-10-31)."""
    devs = {r[0] for r in RULES}
    live = [f for dev in devs for f in our_flows(dev)
            if f.get("priority") == 400]
    added = [f for f in live if f.get("state") == "ADDED"]
    if len(live) == len(RULES) and len(added) == len(RULES):
        print(f"ensure: {len(added)}/{len(RULES)} flows already ADDED — no-op")
        return
    if live:
        print(f"ensure: {len(live)} present but not {len(RULES)}/{len(RULES)} "
              "ADDED — removing and reinstalling")
        remove()
    install()


if __name__ == "__main__":
    try:
        if "--install" in sys.argv:
            install()
        elif "--remove" in sys.argv:
            remove()
        elif "--ensure" in sys.argv:
            ensure()
        elif "--verify" in sys.argv:
            verify()
        else:
            print(__doc__)
            sys.exit(1)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        raise
