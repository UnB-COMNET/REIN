"""
scenario.py — Standardized experiment scenario orchestrator for REIN experiments.

Ensures every experiment starts from the same known-good state:
  1. TEARDOWN  — remove LFT + REIN containers AND the clickhouse-data volume
  2. LFT       — bring up ONOS + 4 gNMI switches + 2 hosts (non-interactive)
  3. REIN      — docker compose up (collector, kafka, clickhouse, otel, deployer, ...)
  4. VERIFY    — ONOS 4 devices available, Kafka receiving, ClickHouse rows growing
  5. SOAK      — hold for a fixed duration so every run has the same data baseline
  6. LOAD      — optional iperf traffic between cl0 and ds0

The persistent `clickhouse-data` named volume is the main source of cross-run
contamination: it survives `docker compose down` and carries rows forward.
teardown() removes it explicitly so runs are isolated.

Usage (programmatic):
    from scenario import rebuild
    with rebuild(lft_mode="1", soak_s=60) as s:
        result = run_my_chart(s)

Usage (CLI — run with sudo + the venv python, same as create_n_run.py):
    sudo ../venv/bin/python3 scenario.py up --mode 1 --soak 60
    sudo ../venv/bin/python3 scenario.py down
    sudo ../venv/bin/python3 scenario.py verify
    sudo ../venv/bin/python3 scenario.py run 02 --mode 1 --soak 60

Run with sudo so that create_n_run.py's internal `sudo docker` calls and the
`docker compose up` work without password prompts mid-pipeline.
"""
from __future__ import annotations

import argparse
import contextlib
import logging
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

# ─── Paths ───────────────────────────────────────────────────────────────────

REIN_ROOT = Path(__file__).resolve().parents[2]          # .../REIN
PROJ_ROOT = REIN_ROOT.parent                              # pai do REIN
LFT_ROOT = PROJ_ROOT / "lft"                              # .../lft
VENV_PY = PROJ_ROOT / "venv" / "bin" / "python3"          # venv python (symlink to system)
COMPOSE_FILE = REIN_ROOT / "docker-compose.yml"
LFT_CREATE_N_RUN = LFT_ROOT / "onos_topologies" / "iperf_experiment" / "create_n_run.py"

# ─── Service endpoints ───────────────────────────────────────────────────────

ONOS_URL = "http://localhost:8181/onos/v1"
ONOS_AUTH = ("onos", "rocks")
CH_URL = "http://localhost:8123"
CH_DB = "otel"

LFT_CONTAINERS = ["c1", "s0", "s1", "s2", "s3", "cl0", "ds0"]
KAFKA_TOPICS = ["otel-metrics-gauge", "otel-metrics-sum"]
EXPECTED_DEVICES = 4

# ─── Timeouts (seconds) ──────────────────────────────────────────────────────

T_ONOS_BOOT = 120       # ONOS container boot → REST up
T_OPENFLOW = 30         # OpenFlow app activation
T_DEVICE_CONNECT = 90   # switches connecting to ONOS
T_REIN_UP = 120         # REIN stack (kafka + clickhouse) healthy
VERIFY_SAMPLE_GAP = 5   # seconds between the two samples for "growing" checks
LFT_TIMEOUT = 300       # create_n_run.py overall

log = logging.getLogger("scenario")


# ─── Scenario handle ─────────────────────────────────────────────────────────

@dataclass
class Scenario:
    """Handle to a live, verified scenario. Passed to experiment functions."""
    onos_url: str = ONOS_URL
    ch_url: str = CH_URL
    ch_db: str = CH_DB
    num_devices: int = 0
    kafka_offsets: dict = field(default_factory=dict)
    soak_s: int = 0


# ─── Subprocess helpers ──────────────────────────────────────────────────────

def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, capture output, raise on failure with context."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 180)
    r = subprocess.run(cmd, **kw)
    if r.returncode != 0:
        raise RuntimeError(
            f"command failed ({r.returncode}): {' '.join(cmd)}\n"
            f"stdout: {r.stdout[-500:]}\nstderr: {r.stderr[-500:]}"
        )
    return r


def _run_quiet(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    """Run a command, swallow failures (return CompletedProcess regardless)."""
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    kw.setdefault("timeout", 180)
    return subprocess.run(cmd, **kw)


def _poll(fn, timeout: int, interval: float = 2.0, label: str = "") -> bool:
    """Call fn() every `interval` seconds until it returns truthy or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(interval)
    log.warning("poll timed out (%ds): %s", timeout, label)
    return False


# ─── ONOS ────────────────────────────────────────────────────────────────────

def _onos_get(path: str) -> dict:
    r = requests.get(f"{ONOS_URL}{path}", auth=ONOS_AUTH, timeout=5)
    r.raise_for_status()
    return r.json()


def onos_devices() -> list[dict]:
    return _onos_get("/devices").get("devices", [])


def onos_available_devices() -> list[dict]:
    return [d for d in onos_devices() if d.get("available")]


def onos_app_active(app: str) -> bool:
    try:
        return _onos_get(f"/applications/{app}").get("state") == "ACTIVE"
    except Exception:
        return False


def activate_openflow() -> bool:
    """Activate the OpenFlow app. Returns True if active after the call."""
    try:
        requests.post(f"{ONOS_URL}/applications/org.onosproject.openflow/active",
                      auth=ONOS_AUTH, timeout=10)
    except Exception:
        pass
    return onos_app_active("org.onosproject.openflow")


def wait_onos_ready() -> bool:
    """Wait for ONOS REST up, OpenFlow app active, and 4 devices available.

    The OpenFlow activation step fixes the race the agent hit: create_n_run.py
    sometimes tries to activate apps before ONOS is fully booted (503 errors),
    leaving devices undiscovered and the collector with 0 gNMI streams.
    """
    if not _poll(lambda: _ok(f"{ONOS_URL}/devices"), T_ONOS_BOOT, label="ONOS REST"):
        raise RuntimeError("ONOS REST never came up")
    log.info("ONOS REST is up")

    if not onos_app_active("org.onosproject.openflow"):
        log.info("OpenFlow app not active — activating")
        activate_openflow()
    if not _poll(lambda: onos_app_active("org.onosproject.openflow"),
                 T_OPENFLOW, label="openflow active"):
        raise RuntimeError("OpenFlow app could not be activated")
    log.info("OpenFlow app is ACTIVE")

    if not _poll(lambda: len(onos_available_devices()) >= EXPECTED_DEVICES,
                 T_DEVICE_CONNECT, label=f"{EXPECTED_DEVICES} devices available"):
        raise RuntimeError(
            f"Only {len(onos_available_devices())} available devices "
            f"after {T_DEVICE_CONNECT}s (expected {EXPECTED_DEVICES})"
        )
    log.info("ONOS has %d available devices", EXPECTED_DEVICES)
    return True


def _ok(url: str) -> bool:
    try:
        return requests.get(url, auth=ONOS_AUTH, timeout=3).ok
    except Exception:
        return False


# ─── ClickHouse ──────────────────────────────────────────────────────────────

def ch_healthy() -> bool:
    try:
        return requests.post(f"{CH_URL}/", params={"query": "SELECT 1"}, timeout=5).ok
    except Exception:
        return False


def ch_count(table: str = "otel_metrics_gauge") -> int:
    try:
        r = requests.post(f"{CH_URL}/", params={"database": CH_DB,
                          "query": f"SELECT count() FROM {table} FORMAT JSON"},
                          timeout=10)
        r.raise_for_status()
        return int(r.json().get("data", [{}])[0].get("count()", 0))
    except Exception:
        return -1


def wait_ch_healthy() -> bool:
    if not _poll(ch_healthy, T_REIN_UP, label="ClickHouse healthy"):
        raise RuntimeError("ClickHouse never became healthy")
    log.info("ClickHouse is healthy")
    return True


# ─── Kafka ───────────────────────────────────────────────────────────────────

def kafka_total_offsets() -> int:
    """Sum of end offsets across the telemetry topics."""
    total = 0
    for topic in KAFKA_TOPICS:
        r = _run_quiet(["docker", "exec", "kafka",
                        "/opt/kafka/bin/kafka-get-offsets.sh",
                        "--bootstrap-server", "localhost:9092",
                        "--topic", topic, "--time", "-1"])
        if r.returncode == 0 and r.stdout.strip():
            try:
                total += int(r.stdout.strip().split(":")[-1])
            except ValueError:
                pass
    return total


def kafka_healthy() -> bool:
    r = _run_quiet(["docker", "exec", "kafka",
                    "/opt/kafka/bin/kafka-topics.sh",
                    "--bootstrap-server", "localhost:9092", "--list"])
    return r.returncode == 0 and "otel-metrics" in (r.stdout or "")


def wait_kafka_healthy() -> bool:
    if not _poll(kafka_healthy, T_REIN_UP, label="Kafka healthy"):
        raise RuntimeError("Kafka never became healthy")
    log.info("Kafka is healthy")
    return True


# ─── Telemetry verification ──────────────────────────────────────────────────

def verify_telemetry() -> Scenario:
    """
    Verify the full telemetry chain is alive and producing data:
      ONOS devices → collector gNMI streams → Kafka → ClickHouse

    Takes two samples VERIFY_SAMPLE_GAP seconds apart and asserts both
    Kafka offsets and ClickHouse rows are growing. This is the structural
    replacement for ad-hoc 'is data flowing?' checks — it catches the
    "0 devices → 0 gNMI streams → 0 Kafka messages" failure mode.
    """
    s = Scenario()

    devs = onos_available_devices()
    s.num_devices = len(devs)
    if s.num_devices < EXPECTED_DEVICES:
        raise RuntimeError(f"ONOS has {s.num_devices} devices, expected {EXPECTED_DEVICES}")

    wait_kafka_healthy()
    wait_ch_healthy()

    log.info("sampling telemetry flow (gap=%ds)...", VERIFY_SAMPLE_GAP)
    kafka_t0 = kafka_total_offsets()
    ch_t0 = ch_count()
    time.sleep(VERIFY_SAMPLE_GAP)
    kafka_t1 = kafka_total_offsets()
    ch_t1 = ch_count()

    s.kafka_offsets = {"before": kafka_t0, "after": kafka_t1,
                       "delta": kafka_t1 - kafka_t0}

    if kafka_t1 <= kafka_t0:
        raise RuntimeError(
            f"Kafka offsets not growing ({kafka_t0} → {kafka_t1}). "
            "Collector not producing — gNMI streams likely dead. "
            "Check: ONOS devices available? gNMI adapters on port 9339? collector logs?"
        )
    log.info("Kafka growing: %d → %d (+%d)", kafka_t0, kafka_t1, kafka_t1 - kafka_t0)

    if ch_t1 <= ch_t0:
        raise RuntimeError(
            f"ClickHouse rows not growing ({ch_t0} → {ch_t1}). "
            "otel-collector or Kafka→CH bridge may be down."
        )
    log.info("ClickHouse growing: %d → %d (+%d)", ch_t0, ch_t1, ch_t1 - ch_t0)

    log.info("✓ telemetry chain verified: %d devices, Kafka +%d, CH +%d",
             s.num_devices, kafka_t1 - kafka_t0, ch_t1 - ch_t0)
    return s


# ─── Traffic load ────────────────────────────────────────────────────────────

def start_iperf():
    """Start iperf3 server on ds0 and a long-running client on cl0 → ds0."""
    _run_quiet(["docker", "exec", "-d", "ds0", "iperf3", "-s", "-D"])
    time.sleep(1)
    _run_quiet(["docker", "exec", "-d", "cl0", "iperf3", "-c",
                "192.168.0.1", "-t", "0", "-i", "5"])
    log.info("iperf started: cl0 → ds0 (192.168.0.1)")


def stop_iperf():
    _run_quiet(["docker", "exec", "ds0", "pkill", "iperf3"])
    _run_quiet(["docker", "exec", "cl0", "pkill", "iperf3"])


# ─── Teardown ────────────────────────────────────────────────────────────────

def teardown():
    """Remove LFT containers, REIN stack, and the clickhouse-data volume.

    The volume removal is the critical step: without it, ClickHouse carries
    rows forward across runs and every experiment sees a different dataset.
    `docker compose down -v` removes the project volume (compose prefixes the
    declared name `clickhouse-data` with the project name, so the unprefixed
    `docker volume rm clickhouse-data` never matched anything). Failures are
    raised, not swallowed.
    """
    log.info("teardown: removing REIN stack (and its volumes)")
    _run(["docker", "compose", "-f", str(COMPOSE_FILE), "down",
          "--remove-orphans", "-v"])

    log.info("teardown: removing LFT containers")
    _run_quiet(["docker", "rm", "-f", *LFT_CONTAINERS])

    log.info("teardown: verifying the clickhouse-data volume is gone")
    r = _run(["docker", "volume", "ls", "--format", "{{.Name}}"])
    remaining = [v for v in r.stdout.splitlines() if "clickhouse-data" in v]
    if remaining:
        log.warning("teardown: volumes still present, removing: %s", remaining)
        _run(["docker", "volume", "rm", "-f", *remaining])

    _run_quiet(["docker", "network", "prune", "-f"])
    log.info("teardown: done")


# ─── Bring-up ────────────────────────────────────────────────────────────────

def bringup_lft(mode: str = "1"):
    """Run create_n_run.py non-interactively, feeding the mode via stdin.

    Mirrors the manual invocation:
      cd ../lft && sudo ../venv/bin/python3 onos_topologies/iperf_experiment/create_n_run.py
    The mode is piped to stdin; sudo prompts go to /dev/tty so they don't
    consume the piped input.
    """
    if not LFT_CREATE_N_RUN.exists():
        raise RuntimeError(f"create_n_run.py not found: {LFT_CREATE_N_RUN}")
    py = str(VENV_PY) if VENV_PY.exists() else sys.executable
    log.info("LFT bring-up: %s create_n_run.py (mode=%s)", py, mode)
    r = subprocess.run(
        [py, str(LFT_CREATE_N_RUN)],
        cwd=str(LFT_ROOT), input=f"{mode}\n", text=True,
        timeout=LFT_TIMEOUT, capture_output=True,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"create_n_run.py failed ({r.returncode})\n"
            f"stdout: {r.stdout[-1500:]}\nstderr: {r.stderr[-1500:]}"
        )
    log.info("LFT create_n_run.py completed")


def bringup_rein():
    """docker compose up the REIN telemetry stack (from the REIN directory)."""
    if not COMPOSE_FILE.exists():
        raise RuntimeError(f"docker-compose.yml not found: {COMPOSE_FILE}")
    log.info("REIN bring-up: docker compose up -d")
    _run(["docker", "compose", "-f", str(COMPOSE_FILE), "up", "-d"],
         cwd=str(REIN_ROOT), timeout=300)
    log.info("REIN stack started")


# ─── Full pipeline ───────────────────────────────────────────────────────────

def _bringup(mode: str, soak_s: int, traffic: str | None) -> Scenario:
    """Shared bring-up sequence: LFT → ONOS ready → REIN → verify → soak → load."""
    bringup_lft(mode)
    wait_onos_ready()
    bringup_rein()
    s = verify_telemetry()
    if soak_s > 0:
        log.info("soaking for %ds (baseline data accumulation)", soak_s)
        time.sleep(soak_s)
        s.soak_s = soak_s
    if traffic == "iperf":
        start_iperf()
    return s


@contextlib.contextmanager
def rebuild(lft_mode: str = "1", soak_s: int = 60, traffic: str | None = None):
    """Context manager: full teardown → bring-up → verify → soak → yield → teardown.

    Use for experiments that mutate state (charts 02, 03, 08) or when you want
    strict isolation. Every run starts from the exact same initial state.
    """
    teardown()
    try:
        s = _bringup(lft_mode, soak_s, traffic)
        yield s
    finally:
        if traffic == "iperf":
            stop_iperf()
        teardown()


@contextlib.contextmanager
def shared(lft_mode: str = "1", soak_s: int = 60, traffic: str | None = None):
    """Context manager: bring-up if not already up → yield (no teardown on exit).

    Use for read-only snapshot experiments (charts 01, 04, 06, 07) that can
    share a live scenario. Reuses a running scenario if the telemetry chain
    is already alive; only brings up if it's not.
    """
    try:
        s = verify_telemetry()
        log.info("scenario already live — reusing")
    except Exception:
        log.info("scenario not live — bringing up")
        s = _bringup(lft_mode, soak_s, traffic)
    yield s


# ─── Chart runner ────────────────────────────────────────────────────────────

CHARTS = {
    "01": "01_telemetry_freshness.py",
    "02": "02_data_loss_outage.py",
    "03": "03_kafka_buffer_replay.py",
    "04": "04_latency_heatmap.py",
    "05": "05_architecture_evolution.py",
    "06": "06_metric_distribution.py",
    "07": "07_onos_api_reduction.py",
    "08": "08_closed_loop_timeline.py",
}

# Charts that mutate state (stop ClickHouse, install flows) → need full rebuild
MUTATING_CHARTS = {"02", "03", "08"}
# Charts that only read a snapshot → can share a live scenario
READONLY_CHARTS = {"01", "04", "05", "06", "07"}


def run_chart(chart_id: str, lft_mode: str = "1", soak_s: int = 60,
              traffic: str | None = None, force_rebuild: bool = False):
    """Run an experiment chart in a standardized scenario.

    Automatically picks rebuild (isolated) vs shared (reused) based on whether
    the chart mutates state, unless force_rebuild is set.
    """
    if chart_id not in CHARTS:
        raise ValueError(f"unknown chart '{chart_id}', available: {sorted(CHARTS)}")

    if chart_id == "02":
        raise RuntimeError(
            "chart 02 requires branch comparison and cannot be run via 'scenario.py run'.\n"
            "Follow the manual procedure in RUNBOOK.md (Phase 3 — chart 02):\n"
            "  1. git checkout feat/kafka-otlp-bridge → scenario.py up → 02_data_loss_outage.py --run → scenario.py down\n"
            "  2. git checkout feat/kafka-in-collector → scenario.py up → 02_data_loss_outage.py --run → scenario.py down\n"
            "  3. 02_data_loss_outage.py --plot\n"
            "Results are keyed by branch name, so the second run does not overwrite the first."
        )

    chart_file = Path(__file__).parent / CHARTS[chart_id]
    use_rebuild = force_rebuild or chart_id in MUTATING_CHARTS
    isolation = "rebuild (isolated)" if use_rebuild else "shared (reused)"
    log.info("chart %s — %s — %s", chart_id, CHARTS[chart_id], isolation)

    cm = rebuild if use_rebuild else shared
    with cm(lft_mode=lft_mode, soak_s=soak_s, traffic=traffic):
        r = subprocess.run([sys.executable, str(chart_file)],
                           cwd=str(chart_file.parent), timeout=600,
                           capture_output=True, text=True)
        print(r.stdout)
        if r.stderr:
            print(r.stderr, file=sys.stderr)
        if r.returncode != 0:
            raise RuntimeError(f"chart {chart_id} exited {r.returncode}")
    log.info("chart %s done", chart_id)


# ─── CLI ─────────────────────────────────────────────────────────────────────

def cli():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    p = argparse.ArgumentParser(
        description="Standardized REIN experiment scenario",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Run with sudo + venv python:\n  sudo ../venv/bin/python3 scenario.py up --mode 1",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_up = sub.add_parser("up", help="teardown → LFT → REIN → verify → soak")
    p_up.add_argument("--mode", default="1", help="LFT create_n_run mode (1-5)")
    p_up.add_argument("--soak", type=int, default=60, help="soak seconds (baseline data)")
    p_up.add_argument("--traffic", choices=["iperf", "none"], default="none")

    sub.add_parser("down", help="teardown containers + clickhouse-data volume")
    sub.add_parser("verify", help="check telemetry chain is alive")

    p_run = sub.add_parser("run", help="run a chart in a standardized scenario")
    p_run.add_argument("chart", help="chart id (01-08)")
    p_run.add_argument("--mode", default="1", help="LFT create_n_run mode (1-5)")
    p_run.add_argument("--soak", type=int, default=60, help="soak seconds")
    p_run.add_argument("--traffic", choices=["iperf", "none"], default="none")
    p_run.add_argument("--rebuild", action="store_true",
                       help="force full rebuild even for read-only charts")

    args = p.parse_args()

    if args.cmd == "up":
        teardown()
        traffic = None if args.traffic == "none" else args.traffic
        s = _bringup(args.mode, args.soak, traffic)
        print(f"\n✓ Scenario up: {s.num_devices} devices, soaked {s.soak_s}s")

    elif args.cmd == "down":
        teardown()

    elif args.cmd == "verify":
        try:
            s = verify_telemetry()
            print(f"\n✓ Telemetry chain alive: {s.num_devices} devices, "
                  f"Kafka +{s.kafka_offsets['delta']}")
        except Exception as e:
            print(f"\n✗ Verification failed: {e}", file=sys.stderr)
            sys.exit(1)

    elif args.cmd == "run":
        traffic = None if args.traffic == "none" else args.traffic
        run_chart(args.chart, lft_mode=args.mode, soak_s=args.soak,
                  traffic=traffic, force_rebuild=args.rebuild)


if __name__ == "__main__":
    cli()
