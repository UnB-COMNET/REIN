"""Shared utilities for REIN experiment scripts

Provides ClickHouse query, Docker control, and matplotlib styling
"""
import json
import os
import subprocess
import time

import requests

CH_URL = os.environ.get("CLICKHOUSE_URL", "http://localhost:8123")
CH_DB = os.environ.get("CLICKHOUSE_DB", "otel")
OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "output")


def ch_query(sql):
    """Execute a ClickHouse query and return rows as list of dicts"""
    fmt_sql = sql.rstrip().rstrip(";") + " FORMAT JSON"
    r = requests.post(f"{CH_URL}/", params={"database": CH_DB, "query": fmt_sql}, timeout=30)
    r.raise_for_status()
    return r.json().get("data", [])


def ch_query_scalar(sql):
    """Execute a ClickHouse query and return a single scalar value"""
    rows = ch_query(sql)
    if rows:
        return list(rows[0].values())[0]
    return None


def docker_cmd(*args):
    """Run a docker command and return output"""
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)


def wait_for_clickhouse(timeout=60):
    """Wait for ClickHouse to become healthy"""
    print("Waiting for ClickHouse...", end=" ", flush=True)
    start = time.time()
    while time.time() - start < timeout:
        try:
            r = requests.post(f"{CH_URL}/", params={"query": "SELECT 1"}, timeout=5)
            if r.ok:
                print("OK")
                return True
        except Exception:
            pass
        time.sleep(2)
    print("TIMEOUT")
    return False


def setup_matplotlib():
    """Configure matplotlib for academic-quality charts"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    plt.rcParams.update({
        "figure.figsize": (10, 6),
        "figure.dpi": 150,
        "font.size": 12,
        "axes.grid": True,
        "grid.alpha": 0.3,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "legend.frameon": False,
    })
    return plt


def save_chart(plt, name):
    """Save chart to output directory and print path"""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    path = os.path.join(OUTPUT_DIR, f"{name}.png")
    plt.tight_layout()
    plt.savefig(path, bbox_inches="tight")
    plt.close()
    print(f"Chart saved: {path}")
    return path
