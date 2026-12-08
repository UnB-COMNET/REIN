"""
Shared utilities for REIN experiments

Provides: metadata collection, 20-minute watchdog, safe branch switching,
ClickHouse counting with sanity checks, Kafka offset tracking, Docker control.
All labels in Brazilian Portuguese.
"""
import json
import os
import platform
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone

import requests

CH_URL = os.environ.get("CLICKHOUSE_URL", "http://localhost:8123")
CH_DB = os.environ.get("CLICKHOUSE_DB", "otel")
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")
RESULTS_DIR = os.path.join(OUTPUT_DIR, "results")
TIME_BUDGET_S = 20 * 60  # 20 minutes hard limit


# ─── Metadata ───────────────────────────────────────────────────────────────

def collect_metadata():
    """Collect experiment metadata: git, versions, host, topology, config"""
    md = {"timestamp_utc": datetime.now(timezone.utc).isoformat()}

    # Git
    md["git"] = {
        "branch": _run(["git", "branch", "--show-current"]),
        "commit": _run(["git", "rev-parse", "HEAD"]),
        "commit_short": _run(["git", "rev-parse", "--short", "HEAD"]),
        "dirty": bool(_run(["git", "status", "--porcelain"]).strip()),
    }

    # Host
    md["host"] = {
        "os": platform.platform(),
        "kernel": platform.release(),
        "cpu_count": os.cpu_count(),
        "python": sys.version.split()[0],
    }
    try:
        with open("/proc/meminfo") as f:
            mem_total = [l for l in f if l.startswith("MemTotal:")][0].split()[1]
            md["host"]["mem_total_kb"] = int(mem_total)
    except Exception:
        pass

    # Docker / container versions
    md["services"] = {}
    for name, cmd in [
        ("clickhouse", ["docker", "exec", "clickhouse", "clickhouse-client", "-q", "SELECT version()"]),
        ("kafka", ["docker", "exec", "kafka", "bash", "-c", "/opt/kafka/bin/kafka-topics.sh --version 2>&1 | head -1"]),
        ("onos", ["docker", "exec", "c1", "bash", "-c", "cat /root/onos/VERSION 2>/dev/null || echo unknown"]),
    ]:
        try:
            md["services"][name] = subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            md["services"][name] = "unavailable"

    # Topology
    try:
        r = requests.get("http://localhost:8181/onos/v1/devices", auth=("onos", "rocks"), timeout=5)
        devs = r.json().get("devices", [])
        md["topology"] = {"num_devices": len(devs), "device_ids": [d["id"] for d in devs]}
    except Exception:
        md["topology"] = {"num_devices": "unavailable"}

    # Config values
    md["config"] = {
        "GNMI_STREAM_ENABLED": os.environ.get("GNMI_STREAM_ENABLED", "true"),
        "GNMI_SAMPLE_INTERVAL_NS": os.environ.get("GNMI_SAMPLE_INTERVAL_NS", "5000000000"),
        "KAFKA_ENABLED": os.environ.get("KAFKA_ENABLED", "true"),
        "COLLECTOR_INTERVAL": os.environ.get("COLLECTOR_INTERVAL", "5"),
        "OTEL_EXPORT_INTERVAL": os.environ.get("OTEL_EXPORT_INTERVAL", "5"),
    }
    return md


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()


# ─── Watchdog ────────────────────────────────────────────────────────────────

class Watchdog:
    """20-minute hard limit. Call check() frequently; raises on expiry."""
    def __init__(self, budget_s=TIME_BUDGET_S, label=""):
        self.start = time.time()
        self.budget = budget_s
        self.label = label
        self.expired = False

    def elapsed(self):
        return time.time() - self.start

    def remaining(self):
        return self.budget - self.elapsed()

    def check(self):
        if self.elapsed() >= self.budget:
            self.expired = True
            raise TimeoutError(f"Watchdog expired ({self.label}): {self.elapsed():.0f}s >= {self.budget}s")

    def print_budget(self, plan):
        print(f"[watchdog] {self.label} budget={self.budget}s, plan: {plan}")
        print(f"[watchdog] elapsed={self.elapsed():.0f}s remaining={self.remaining():.0f}s")


# ─── Branch switching ─────────────────────────────────────────────────────────

_original_branch = None


def remember_branch():
    global _original_branch
    _original_branch = _run(["git", "branch", "--show-current"])
    print(f"[branch] remembered: {_original_branch}")


def ensure_clean_tree():
    status = _run(["git", "status", "--porcelain"])
    if status.strip():
        print(f"[branch] WORKING TREE NOT CLEAN:\n{status}")
        return False
    return True


@contextmanager
def switch_branch(target_branch):
    """Context manager: switch to target_branch, yield, switch back.
    Uses git checkout (not worktree) because docker-compose paths are relative.
    Always returns to original branch, even on error."""
    global _original_branch
    if _original_branch is None:
        _original_branch = _run(["git", "branch", "--show-current"])
    current = _run(["git", "branch", "--show-current"])
    if current == target_branch:
        print(f"[branch] already on {target_branch}")
        yield target_branch
        return
    if not ensure_clean_tree():
        raise RuntimeError("Working tree not clean — cannot switch branches")
    print(f"[branch] switching {current} → {target_branch}")
    subprocess.run(["git", "checkout", target_branch], check=True, capture_output=True, text=True)
    try:
        yield target_branch
    finally:
        print(f"[branch] restoring → {_original_branch}")
        subprocess.run(["git", "checkout", _original_branch], check=False, capture_output=True, text=True)


# ─── Docker control ──────────────────────────────────────────────────────────

def docker_stop(name):
    subprocess.run(["docker", "stop", name], capture_output=True, timeout=30)
    print(f"[docker] stopped {name}")


def docker_start(name):
    subprocess.run(["docker", "start", name], capture_output=True, timeout=30)
    print(f"[docker] started {name}")


def wait_healthy(name, timeout=60):
    """Wait for a container to become healthy"""
    print(f"[docker] waiting for {name}...", end=" ", flush=True)
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = subprocess.run(["docker", "inspect", "--format", "{{.State.Health.Status}}", name],
                             capture_output=True, text=True, timeout=5)
            if "healthy" in r.stdout:
                print("healthy")
                return True
        except Exception:
            pass
        time.sleep(2)
    # Fallback: check if it's running
    r = subprocess.run(["docker", "inspect", "--format", "{{.State.Running}}", name],
                     capture_output=True, text=True, timeout=5)
    if "true" in r.stdout:
        print("running (no healthcheck)")
        return True
    print("TIMEOUT")
    return False


def rebuild_service(service, timeout=300):
    """Rebuild and restart a docker-compose service"""
    print(f"[docker] rebuilding {service}...")
    subprocess.run(["docker", "compose", "up", "-d", "--build", service],
                  capture_output=True, text=True, timeout=timeout)
    print(f"[docker] {service} rebuilt")


# ─── ClickHouse counting ─────────────────────────────────────────────────────

def ch_query(sql):
    """Execute ClickHouse query, return rows as list of dicts"""
    fmt_sql = sql.rstrip().rstrip(";") + " FORMAT JSON"
    r = requests.post(f"{CH_URL}/", params={"database": CH_DB, "query": fmt_sql}, timeout=30)
    r.raise_for_status()
    return r.json().get("data", [])


def ch_scalar(sql):
    """Execute ClickHouse query, return single scalar"""
    rows = ch_query(sql)
    if rows:
        return list(rows[0].values())[0]
    return None


def count_all_metric_rows():
    """Count rows in ALL metric destination tables (gauge + sum).
    Returns dict with per-table and total counts."""
    counts = {}
    for table in ["otel_metrics_gauge", "otel_metrics_sum"]:
        try:
            c = int(float(ch_scalar(f"SELECT count() FROM {table}") or 0))
        except Exception:
            c = -1  # table doesn't exist
        counts[table] = c
    counts["total"] = sum(v for v in counts.values() if v >= 0)
    return counts


def count_distinct_rows():
    """Count distinct rows by a stable key (MetricName + Attributes + TimeUnix + Value)
    to detect duplicates from at-least-once Kafka delivery."""
    try:
        d = int(float(ch_scalar(
            "SELECT count() FROM ("
            "SELECT DISTINCT MetricName, Attributes, TimeUnix, Value "
            "FROM otel_metrics_gauge"
            ")"  # Note: can't easily dedup across gauge+sum; this is gauge-only
        ) or 0))
    except Exception:
        d = -1
    return d


def sanity_check_counts(label=""):
    """Sanity check: compare total rows vs distinct rows, verify table existence"""
    counts = count_all_metric_rows()
    distinct = count_distinct_rows()
    print(f"[sanity] {label} gauge={counts['otel_metrics_gauge']} sum={counts['otel_metrics_sum']} total={counts['total']} distinct_gauge={distinct}")
    if counts["otel_metrics_gauge"] >= 0 and distinct >= 0 and counts["otel_metrics_gauge"] != distinct:
        print(f"[sanity] WARNING: gauge rows ({counts['otel_metrics_gauge']}) != distinct ({distinct}) — possible duplicates")
    return counts


# ─── Kafka offset tracking ───────────────────────────────────────────────────

def get_kafka_offsets():
    """Get total message count from Kafka topics (sum of all topic end offsets)"""
    total = 0
    topics = {}
    for topic in ["otel-metrics-gauge", "otel-metrics-sum", "otel-metrics"]:
        try:
            r = subprocess.run(
                ["docker", "exec", "kafka", "/opt/kafka/bin/kafka-get-offsets.sh",
                 "--bootstrap-server", "localhost:9092", "--topic", topic, "--time", "-1"],
                capture_output=True, text=True, timeout=15
            )
            if r.returncode == 0 and r.stdout.strip():
                offset = int(r.stdout.strip().split(":")[-1])
                topics[topic] = offset
                total += offset
        except Exception:
            topics[topic] = "unavailable"
    return {"total": total, "per_topic": topics}


# ─── File I/O ────────────────────────────────────────────────────────────────

def save_results(name, data):
    """Save raw results to results/ directory as JSON"""
    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, f"{name}.json")
    with open(path, "w") as f:
        json.dump(data, f, indent=2, default=str)
    print(f"[results] saved to {path}")
    return path


def load_results(name):
    """Load raw results from results/ directory"""
    path = os.path.join(RESULTS_DIR, f"{name}.json")
    with open(path) as f:
        return json.load(f)


def save_summary(name, summary):
    """Save summary JSON alongside results"""
    path = os.path.join(RESULTS_DIR, f"{name}_summary.json")
    with open(path, "w") as f:
        json.dump(summary, f, indent=2, default=str)
    print(f"[summary] saved to {path}")
    return path


# ─── Matplotlib setup ────────────────────────────────────────────────────────

def setup_matplotlib():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "figure.figsize": (10, 6),
        "figure.dpi": 300,
        "font.size": 11,
        "axes.grid": True,
        "grid.alpha": 0.3,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "legend.frameon": False,
        "savefig.bbox": "tight",
    })
    return plt


def save_chart(plt, name):
    """Save chart as PNG (300 dpi) and PDF (vector)"""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    png_path = os.path.join(OUTPUT_DIR, f"{name}.png")
    pdf_path = os.path.join(OUTPUT_DIR, f"{name}.pdf")
    plt.savefig(png_path, dpi=300, bbox_inches="tight")
    plt.savefig(pdf_path, bbox_inches="tight")
    plt.close()
    print(f"[chart] saved: {png_path} + {pdf_path}")
    return png_path
