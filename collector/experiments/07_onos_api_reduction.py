"""
Chart 7: ONOS API Call Reduction (rework — measured, windowed)

07a — Collector axis: baseline (ONOS REST polling, branch
      feat/sdn-metrics-and-logs) vs current (gNMI streaming).
      ONOS API calls counted per 5 s cycle, by category, from TWO
      independent sources:
        (a) counting proxy in front of ONOS REST (127.0.0.1:8182 -> 8181)
        (b) collector log lines + sdn.onos.requests counter in ClickHouse
      Karaf CLI invocations counted from `docker events` (exec_create on c1).
      ONOS CPU/memory sampled from `docker stats` in stream mode — measured
      ~4 samples/s PER CONTAINER in bursts (median inter-sample delta 6-7 ms,
      p90 ~0.5 s; Docker 29.1.3), NOT 1 sample/s.

--run assumes the stack is ALREADY UP (scenario.py up on the current branch,
or manual bring-up for the baseline worktree). It then:
  1. starts the counting proxy on 127.0.0.1:8182
  2. restarts the collector with ONOS_BASE_URL=http://localhost:8182
     (env var override — no application code is changed)
  3. waits for collector cycles and verifies each log pattern against real
     log lines (3 samples per pattern, saved to the results)
  4. runs a measurement window (default 300 s): proxy log + docker stats
  5. collects docker events, collector/deployer logs, sdn.onos.requests
  6. saves raw data + summary to output/results/07_api/<label>/

--plot reads the saved results and generates the charts (PT-BR, 300 dpi,
PNG + PDF).

Usage:
  python 07_onos_api_reduction.py --run --label baseline --source-commit <sha> \
      [--source-repo /path/to/repo] [--window 300]
  python 07_onos_api_reduction.py --run --label current --source-commit <sha>
  python 07_onos_api_reduction.py --plot
"""
import json
import os
import re
import statistics
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from _utils import (
    ch_query, ch_query_scalar, docker_cmd, wait_for_clickhouse,
    setup_matplotlib, save_chart, OUTPUT_DIR,
)

plt = setup_matplotlib()

RESULTS_DIR = os.path.join(OUTPUT_DIR, "results", "07_api")
PROXY_PORT = 8182
UPSTREAM = "http://127.0.0.1:8181"
COLLECTOR_ONOS_URL = f"http://localhost:{PROXY_PORT}"
BUCKET_S = 5  # measurement bucket (NOT the collector cycle: baseline ≈10 s, current ≈5 s)


# ─── Counting proxy (measurement source a) ──────────────────────────────────

class CountingProxy:
    """Forwarding proxy ONOS REST <- proxy <- collector, logging every request."""

    def __init__(self, log_path: str):
        self.records: list[dict] = []
        self.log_path = log_path
        open(log_path, "w").close()  # truncate any previous partial run
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _proxy(self):
                ts = time.time()
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else None
                req = Request(UPSTREAM + self.path, data=body, method=self.command)
                for k, v in self.headers.items():
                    if k.lower() not in ("host", "content-length", "connection"):
                        req.add_header(k, v)
                status, data = 502, b""
                try:
                    with urlopen(req, timeout=30) as resp:
                        status, data = resp.status, resp.read()
                except HTTPError as e:
                    status, data = e.code, e.read()
                except Exception as e:
                    self.send_response(502)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    outer._record(ts, self.command, self.path, 502, 0, error=str(e))
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                outer._record(ts, self.command, self.path, status, len(data), error=None)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _proxy

            def log_message(self, *a):  # silence stderr noise
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", PROXY_PORT), Handler)
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _record(self, ts, method, path, status, resp_bytes, error):
        rec = {
            "ts": round(ts, 3), "method": method, "path": path,
            "status": status, "resp_bytes": resp_bytes,
        }
        if error:
            rec["error"] = error
        self.records.append(rec)
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec) + "\n")

    def start(self):
        self._thread.start()

    def stop(self):
        self.server.shutdown()


def categorize_path(path: str) -> str:
    """Classify an ONOS REST request path into a measurement category."""
    p = path.split("?")[0]
    if p.startswith("/onos/v1/devices/") and p.endswith("/ports"):
        return "port_map"
    if p.startswith("/onos/v1/devices"):
        return "devices"
    if p.startswith("/onos/v1/links"):
        return "links"
    if p.startswith("/onos/v1/statistics/ports/"):
        return "port_stats"
    if p.startswith("/onos/v1/flows"):
        return "flows"
    return "other"


# ─── Log / event parsing helpers ─────────────────────────────────────────────

def _parse_docker_ts(ts_str: str) -> float:
    """Parse docker RFC3339 timestamps to unix seconds.

    Handles both forms docker emits:
      docker logs --timestamps:  2026-10-26T01:47:15.786104388Z   (UTC)
      docker events:            2026-10-25T22:48:56.225023478-03:00 (local offset)
    """
    m = re.match(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?",
        ts_str,
    )
    if not m:
        return 0.0
    main, frac, off = m.groups()
    dt = datetime.fromisoformat(main)
    if frac:
        dt = dt.replace(microsecond=int(frac[:6].ljust(6, "0")))
    if off and off != "Z":
        sign = 1 if off[0] == "+" else -1
        dt = dt.replace(tzinfo=timezone(sign * timedelta(hours=int(off[1:3]),
                                                      minutes=int(off[4:6]))))
    else:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


def docker_logs_ts(container: str) -> str:
    r = subprocess.run(["docker", "logs", "--timestamps", container],
                       capture_output=True, text=True, timeout=120)
    return r.stdout + r.stderr


def verify_patterns(log_text: str) -> dict:
    """Verify each expected log pattern against real collector log lines.

    Returns {pattern: {"count": n, "samples": [up to 3 lines]}} and prints
    the samples so the operator can eyeball them before the window opens.
    """
    patterns = {
        "cycle":      "--- cycle",
        "devices":    "devices  ",
        "links":      "links  ",
        "port_stats": "port_stats  ",
        "flows":      "flows  ",
        "topology":   "Topology:",
    }
    out = {}
    print("\n--- Pattern verification (collector log) ---")
    for name, pat in patterns.items():
        lines = [ln for ln in log_text.splitlines() if pat in ln]
        samples = lines[:3]
        out[name] = {"pattern": pat, "count": len(lines), "samples": samples}
        print(f"  [{name}] pattern={pat!r} count={len(lines)}")
        for s in samples:
            print(f"      {s[:160]}")
    return out


def parse_karaf_events(events_text: str, t0: float, t1: float) -> list[dict]:
    """Extract Karaf CLI exec_create events on c1 within [t0, t1].

    docker events line format:
      <ts> container exec_create: <cmd> <container-id-hash> (execID=..., name=c1, ...)
    """
    out = []
    for line in events_text.splitlines():
        if "exec_create" not in line:
            continue
        if "karaf" not in line and "/client" not in line:
            continue
        m = re.match(r"(\S+)\s+container\s+exec_create:\s*(.+?)\s*\(execID=", line)
        if not m:
            continue
        ts = _parse_docker_ts(m.group(1))
        if not (t0 <= ts <= t1):
            continue
        cmd = re.sub(r"\s+[0-9a-f]{64}$", "", m.group(2)).strip()  # drop id hash
        if "link-latencies" in cmd:
            kind = "karaf_link_latencies"
        elif re.search(r"['\"]?links['\"]?\s*$", cmd):
            kind = "karaf_links"
        else:
            kind = "karaf_other"
        out.append({"ts": round(ts, 3), "kind": kind, "cmd": cmd[:200]})
    return out


# ─── docker stats sampler ────────────────────────────────────────────────────

class StatsSampler:
    """Stream `docker stats` and timestamp every line (~1 s cadence)."""

    def __init__(self, containers: list[str], csv_path: str):
        self.csv_path = csv_path
        self.records: list[list] = []
        self._p = subprocess.Popen(
            ["docker", "stats", "--format",
             "{{.Name}},{{.CPUPerc}},{{.MemUsage}}", *containers],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._running = True

    def _read(self):
        for line in self._p.stdout:
            if not self._running:
                break
            line = _strip_ansi(line).strip()
            if not line or "CPU" in line:
                continue
            self.records.append([round(time.time(), 3)] + line.split(",", 2))

    def start(self):
        self._thread.start()

    def stop(self):
        self._running = False
        self._p.terminate()
        try:
            self._p.wait(timeout=5)
        except Exception:
            self._p.kill()
        with open(self.csv_path, "w") as f:
            f.write("ts,name,cpu_perc,mem_usage\n")
            for row in self.records:
                f.write(",".join(str(x) for x in row) + "\n")


# ─── Aggregation ─────────────────────────────────────────────────────────────

def bucket_of(ts: float, t0: float) -> int:
    return int((ts - t0) // BUCKET_S)


def mean_sd(values: list[float]) -> dict:
    if not values:
        return {"mean": None, "sd": None, "n": 0}
    return {
        "mean": round(statistics.mean(values), 3),
        "sd": round(statistics.stdev(values), 3) if len(values) > 1 else 0.0,
        "n": len(values),
    }


def aggregate_proxy(records: list[dict], t0: float, t1: float) -> dict:
    """Per-category calls and bytes per 5 s bucket (source a)."""
    n_buckets = int((t1 - t0) // BUCKET_S)
    calls = {}
    bytes_ = {}
    for rec in records:
        if not (t0 <= rec["ts"] <= t1) or rec.get("error"):
            continue
        b = bucket_of(rec["ts"], t0)
        if b < 0 or b >= n_buckets:
            continue
        cat = categorize_path(rec["path"])
        calls.setdefault(cat, [0] * n_buckets)[b] += 1
        bytes_.setdefault(cat, [0] * n_buckets)[b] += rec["resp_bytes"]
    out = {"calls_per_bucket": {}, "bytes_per_bucket": {}, "n_buckets": n_buckets}
    for cat, per_b in calls.items():
        out["calls_per_bucket"][cat] = mean_sd([float(v) for v in per_b])
        out["bytes_per_bucket"][cat] = mean_sd([float(v) for v in bytes_[cat]])
    out["total_calls"] = sum(sum(v) for v in calls.values())
    return out


def aggregate_log_lines(log_text: str, pattern: str, t0: float, t1: float) -> dict:
    """Per-bucket count of a log pattern (source b, client side)."""
    n_buckets = int((t1 - t0) // BUCKET_S)
    per_b = [0] * n_buckets
    total = 0
    for line in log_text.splitlines():
        if pattern not in line:
            continue
        parts = line.split(" ", 1)
        if len(parts) < 2:
            continue
        ts = _parse_docker_ts(parts[0])
        if not (t0 <= ts <= t1):
            continue
        total += 1
        b = bucket_of(ts, t0)
        if 0 <= b < n_buckets:
            per_b[b] += 1
    return {"per_cycle": mean_sd([float(v) for v in per_b]), "total_in_window": total}


def aggregate_onos_requests(rows: list[dict], t0: float, t1: float) -> dict:
    """sdn.onos.requests per 5 s bucket (source b, ClickHouse).

    The OTel counter is exported with CUMULATIVE temporality: each row's Value
    is the running total, not the per-cycle delta. Consecutive-difference the
    exported values, then bucket the deltas.
    """
    n_buckets = int((t1 - t0) // BUCKET_S)
    pts = sorted((float(r["t"]), float(r["v"])) for r in rows)
    per_b = [0.0] * n_buckets
    for (ta, va), (tb, vb) in zip(pts, pts[1:]):
        d = vb - va
        if d < 0:
            d = vb  # counter reset (e.g. collector restart)
        b = bucket_of(tb, t0)
        if 0 <= b < n_buckets:
            per_b[b] += d
    return {"per_cycle": mean_sd(per_b), "per_bucket": per_b,
            "total_delta_in_window": round(sum(
                vb - va if vb >= va else vb
                for (ta, va), (tb, vb) in zip(pts, pts[1:])
                if t0 <= tb <= t1), 1)}


def log_cycle_stats(log_text: str, t0: float, t1: float) -> dict:
    """Measured collector cycle period and cycle-start -> Topology gap.

    The gap includes the Karaf CLI call when the architecture uses one
    (REST discovery itself takes ~0.1 s), so it is a direct indicator of
    the CLI's per-cycle cost.
    """
    cycle_ts, topo_pairs = [], []
    last_cycle = None
    for line in log_text.splitlines():
        parts = line.split(" ", 1)
        if len(parts) < 2:
            continue
        ts = _parse_docker_ts(parts[0])
        if not (t0 <= ts <= t1):
            continue
        if "--- cycle" in line:
            cycle_ts.append(ts)
            last_cycle = ts
        elif "Topology:" in line and last_cycle is not None:
            topo_pairs.append(ts - last_cycle)
            last_cycle = None
    periods = [b - a for a, b in zip(cycle_ts, cycle_ts[1:])]
    return {
        "cycles_in_window": len(cycle_ts),
        "cycle_period_s": mean_sd([round(p, 2) for p in periods]),
        "cycle_start_to_topology_s": mean_sd([round(g, 2) for g in topo_pairs]),
    }


def fetch_onos_requests(t0: float, t1: float) -> tuple[list[dict], str | None]:
    """Fetch sdn.onos.requests rows from ClickHouse, starting 30 s before t0
    so the first in-window cumulative->delta conversion has an anchor."""
    try:
        probe = ch_query(
            "SELECT * FROM otel_metrics_sum WHERE MetricName = 'sdn.onos.requests' "
            f"AND toUnixTimestamp(TimeUnix) >= {int(t0) - 30} "
            f"AND toUnixTimestamp(TimeUnix) <= {int(t1)} LIMIT 1"
        )
        if not probe:
            return [], None
        vcol = "Value" if "Value" in probe[0] else "value"
        rows = ch_query(
            "SELECT toUnixTimestamp(TimeUnix) AS t, "
            f"SUM(toFloat64({vcol})) AS v "
            "FROM otel_metrics_sum WHERE MetricName = 'sdn.onos.requests' "
            f"AND toUnixTimestamp(TimeUnix) >= {int(t0) - 30} "
            f"AND toUnixTimestamp(TimeUnix) <= {int(t1)} "
            "GROUP BY t ORDER BY t"
        )
        return rows, None
    except Exception as e:
        return [], str(e)


def aggregate_stats(records: list[list], name: str) -> dict:
    """CPU%/memory for one container from the stats stream."""
    cpus, mems = [], []
    for row in records:
        # row = [ts, name, cpu_perc, mem_usage]
        if len(row) < 4 or row[1] != name:
            continue
        try:
            cpus.append(float(row[2].rstrip("%")))
        except Exception:
            pass
        mem = row[3].split("/")[0].strip()
        mems.append(mem)
    return {"cpu_perc": mean_sd(cpus), "mem_usage_samples": len(mems),
            "mem_first": mems[0] if mems else None, "mem_last": mems[-1] if mems else None}


class EventsSampler:
    """Stream `docker events` for c1 LIVE during the window.

    The daemon's event ring buffer overflows quickly (healthcheck execs on
    other containers evict old events), so retroactive --since/--until
    queries undercount. Capturing live avoids the eviction.
    """

    def __init__(self, path: str):
        self.path = path
        self.lines: list[str] = []
        self._p = subprocess.Popen(
            ["docker", "events", "--filter", "container=c1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._running = True

    def _read(self):
        for line in self._p.stdout:
            if not self._running:
                break
            self.lines.append(line)

    def start(self):
        self._thread.start()

    def stop(self):
        self._running = False
        self._p.terminate()
        try:
            self._p.wait(timeout=5)
        except Exception:
            self._p.kill()
        with open(self.path, "w") as f:
            f.writelines(self.lines)


# ─── Run phase ───────────────────────────────────────────────────────────────

def _git_info(repo: str) -> dict:
    def g(*args):
        return subprocess.run(["git", "-C", repo, *args],
                              capture_output=True, text=True).stdout.strip()
    return {
        "branch": g("branch", "--show-current") or "(detached)",
        "commit": g("rev-parse", "--short", "HEAD"),
        "dirty_files": [l for l in g("status", "--porcelain").splitlines() if l],
    }


def _image_id(container: str) -> str:
    r = docker_cmd("inspect", "--format", "{{.Image}} {{.Config.Image}}", container)
    return r.stdout.strip()


def restart_collector() -> None:
    """Recreate the collector pointing ONOS REST at the counting proxy."""
    docker_cmd("rm", "-f", "collector")
    r = subprocess.run(
        ["docker", "run", "-d", "--name", "collector",
         "--network", "host",
         "-v", "/var/run/docker.sock:/var/run/docker.sock",
         "-e", f"ONOS_BASE_URL={COLLECTOR_ONOS_URL}",
         "rein_collector"],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"docker run collector failed: {r.stderr}")


def wait_collector_cycles(min_cycles: int = 2, timeout: int = 120) -> bool:
    print("Waiting for collector cycles...", end=" ", flush=True)
    start = time.time()
    while time.time() - start < timeout:
        r = docker_cmd("logs", "collector")
        # Python logging writes to stderr — count both streams
        n = (r.stdout + r.stderr).count("--- cycle")
        if n >= min_cycles:
            print(f"OK ({n} cycles)")
            return True
        time.sleep(3)
    print("TIMEOUT")
    return False


def run_test(label: str, source_commit: str, source_repo: str, window_s: int):
    print(f"=== Chart 7: ONOS API measurement ===")
    print(f"  Label:         {label}")
    print(f"  Source commit: {source_commit}")
    print(f"  Source repo:   {source_repo}")
    print(f"  Window:        {window_s}s")

    if not wait_for_clickhouse(timeout=30):
        print("ERROR: ClickHouse not available")
        return

    out_dir = os.path.join(RESULTS_DIR, label)
    os.makedirs(out_dir, exist_ok=True)
    proxy_log_path = os.path.join(out_dir, "proxy_log.jsonl")

    # 1. counting proxy
    proxy = CountingProxy(proxy_log_path)
    proxy.start()
    print(f"Counting proxy on 127.0.0.1:{PROXY_PORT} -> {UPSTREAM}")

    stats = None
    events = EventsSampler(os.path.join(out_dir, "docker_events.log"))
    events.start()
    try:
        # 2. collector -> proxy (env override, no code change)
        restart_collector()
        if not wait_collector_cycles():
            print("ERROR: collector did not produce cycles — aborting")
            return

        # 3. verify patterns against real log lines (3 samples each)
        log_text = docker_logs_ts("collector")
        pattern_check = verify_patterns(log_text)

        # which containers exist for the stats stream
        existing = []
        for c in ("c1", "collector", "deployer"):
            if docker_cmd("inspect", c).returncode == 0:
                existing.append(c)
        stats = StatsSampler(existing, os.path.join(out_dir, "docker_stats.csv"))
        stats.start()

        # 4. measurement window
        t0 = time.time()
        t0_iso = datetime.fromtimestamp(t0, timezone.utc).isoformat()
        print(f"\nWindow open:  {t0_iso} ({t0:.3f})")
        time.sleep(window_s)
        t1 = time.time()
        t1_iso = datetime.fromtimestamp(t1, timezone.utc).isoformat()
        print(f"Window close: {t1_iso} ({t1:.3f})")
    finally:
        if stats:
            stats.stop()
        events.stop()
        proxy.stop()

    # 5. collect independent sources (events were captured live)
    events_text = "".join(events.lines)

    collector_log = docker_logs_ts("collector")
    with open(os.path.join(out_dir, "collector.log"), "w") as f:
        f.write(collector_log)

    deployer_log = ""
    if docker_cmd("inspect", "deployer").returncode == 0:
        deployer_log = docker_logs_ts("deployer")
        with open(os.path.join(out_dir, "deployer.log"), "w") as f:
            f.write(deployer_log)

    # sdn.onos.requests from ClickHouse (cumulative counter; deltas in aggregate)
    onos_requests_rows, ch_error = fetch_onos_requests(t0, t1)
    with open(os.path.join(out_dir, "onos_requests.csv"), "w") as f:
        f.write("t,v\n")
        for row in onos_requests_rows:
            f.write(f"{row['t']},{row['v']}\n")

    # 6. aggregate
    proxy_agg = aggregate_proxy(proxy.records, t0, t1)
    log_counts = {
        "cycle":   aggregate_log_lines(collector_log, "--- cycle", t0, t1),
        "devices": aggregate_log_lines(collector_log, "devices  ", t0, t1),
        "links":   aggregate_log_lines(collector_log, "links  ", t0, t1),
        "port_stats": aggregate_log_lines(collector_log, "port_stats  ", t0, t1),
        "flows":   aggregate_log_lines(collector_log, "flows  ", t0, t1),
    }
    karaf_events = parse_karaf_events(events_text, t0, t1)
    karaf_counts = {}
    for ev in karaf_events:
        karaf_counts[ev["kind"]] = karaf_counts.get(ev["kind"], 0) + 1
    with open(os.path.join(out_dir, "karaf_events.json"), "w") as f:
        json.dump(karaf_events, f, indent=2)

    onos_requests_agg = aggregate_onos_requests(onos_requests_rows, t0, t1)

    stats_records = stats.records if stats else []
    c1_stats = aggregate_stats(stats_records, "c1")
    collector_stats = aggregate_stats(stats_records, "collector")

    # sanity: proxy must have seen traffic, else the run is invalid
    if proxy_agg["total_calls"] == 0:
        print("WARNING: proxy recorded 0 requests — collector is NOT using the "
              "proxy; run is INVALID")

    summary = {
        "label": label,
        "source_commit": source_commit,
        "source_repo": source_repo,
        "git": _git_info(source_repo),
        "window": {"t0": round(t0, 3), "t1": round(t1, 3),
                   "t0_iso": t0_iso, "t1_iso": t1_iso, "window_s": window_s},
        "bucket_s": BUCKET_S,
        "images": {c: _image_id(c) for c in ("c1", "collector", "deployer")
                   if docker_cmd("inspect", c).returncode == 0},
        "versions": {
            "clickhouse": ch_query_scalar("SELECT version()"),
            "docker": subprocess.run(["docker", "--version"], capture_output=True,
                                     text=True).stdout.strip(),
            "onos_image": _image_id("c1").split(" ", 1)[-1],
        },
        "pattern_verification": pattern_check,
        "proxy": proxy_agg,                       # source a
        "collector_log_counts": log_counts,       # source b (client side)
        "onos_requests_clickhouse": {             # source b (counter)
            "per_cycle": onos_requests_agg["per_cycle"],
            "total_delta_in_window": onos_requests_agg["total_delta_in_window"],
            "temporality": "cumulative (deltas computed)",
            "error": ch_error,
        },
        "karaf_cli_derived": {
            "total": round(onos_requests_agg["total_delta_in_window"]
                           - proxy_agg["total_calls"], 1),
            "method": "sdn.onos.requests total delta minus proxy total calls "
                      "(the counter increments once per Karaf CLI invocation)",
        },
        "cycle_stats": log_cycle_stats(collector_log, t0, t1),
        "karaf_cli": {"counts_in_window": karaf_counts,
                      "total": len(karaf_events)},
        "onos_stats": c1_stats,
        "collector_stats": collector_stats,
        "proxy_sanity_total_calls": proxy_agg["total_calls"],
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)

    # report
    print(f"\n--- Source (a): counting proxy — calls per {BUCKET_S}s bucket ---")
    for cat, agg in sorted(proxy_agg["calls_per_bucket"].items()):
        print(f"  {cat:12s}: {agg['mean']} ± {agg['sd']}  (n={agg['n']} buckets)")
    print(f"  total calls in window: {proxy_agg['total_calls']}")
    print(f"--- Source (b): collector log lines in window ---")
    for name, agg in log_counts.items():
        print(f"  {name:12s}: total={agg['total_in_window']}  "
              f"per cycle={agg['per_cycle']['mean']} ± {agg['per_cycle']['sd']}")
    print(f"--- Source (b): sdn.onos.requests (ClickHouse) ---")
    pc = onos_requests_agg["per_cycle"]
    print(f"  per cycle: {pc['mean']} ± {pc['sd']}  (n={pc['n']})"
          + (f"  ERROR: {ch_error}" if ch_error else ""))
    print(f"--- Karaf CLI (docker events, exec_create on c1) ---")
    for kind, n in sorted(karaf_counts.items()):
        print(f"  {kind:22s}: {n}")
    print(f"--- ONOS (c1) docker stats ---")
    print(f"  CPU: {c1_stats['cpu_perc']['mean']}% ± {c1_stats['cpu_perc']['sd']}% "
          f"(n={c1_stats['cpu_perc']['n']})")
    print(f"  mem: {c1_stats['mem_first']} -> {c1_stats['mem_last']}")
    print(f"\nRaw data + summary saved to {out_dir}")


def reaggregate(label: str):
    """Rebuild summary.json from the saved RAW data (no new measurement).

    Used when an aggregation bug is fixed after a run: the raw proxy log,
    docker events, collector log, stats CSV and ClickHouse are re-read with
    the current parsers. ClickHouse must still be up (it re-queries
    sdn.onos.requests).
    """
    out_dir = os.path.join(RESULTS_DIR, label)
    summary_path = os.path.join(out_dir, "summary.json")
    if not os.path.exists(summary_path):
        print(f"ERROR: {summary_path} not found")
        return
    with open(summary_path) as f:
        summary = json.load(f)
    t0 = summary["window"]["t0"]
    t1 = summary["window"]["t1"]

    # raw proxy log
    records = []
    with open(os.path.join(out_dir, "proxy_log.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line:
                records.append(json.loads(line))
    proxy_agg = aggregate_proxy(records, t0, t1)

    # collector log counts
    with open(os.path.join(out_dir, "collector.log")) as f:
        collector_log = f.read()
    log_counts = {
        "cycle":   aggregate_log_lines(collector_log, "--- cycle", t0, t1),
        "devices": aggregate_log_lines(collector_log, "devices  ", t0, t1),
        "links":   aggregate_log_lines(collector_log, "links  ", t0, t1),
        "port_stats": aggregate_log_lines(collector_log, "port_stats  ", t0, t1),
        "flows":   aggregate_log_lines(collector_log, "flows  ", t0, t1),
    }

    # karaf events
    with open(os.path.join(out_dir, "docker_events.log")) as f:
        events_text = f.read()
    karaf_events = parse_karaf_events(events_text, t0, t1)
    karaf_counts = {}
    for ev in karaf_events:
        karaf_counts[ev["kind"]] = karaf_counts.get(ev["kind"], 0) + 1
    with open(os.path.join(out_dir, "karaf_events.json"), "w") as f:
        json.dump(karaf_events, f, indent=2)

    # onos.requests (re-query ClickHouse)
    onos_requests_rows, ch_error = fetch_onos_requests(t0, t1)
    with open(os.path.join(out_dir, "onos_requests.csv"), "w") as f:
        f.write("t,v\n")
        for row in onos_requests_rows:
            f.write(f"{row['t']},{row['v']}\n")
    onos_requests_agg = aggregate_onos_requests(onos_requests_rows, t0, t1)

    # docker stats CSV -> records
    stats_records = []
    with open(os.path.join(out_dir, "docker_stats.csv")) as f:
        next(f)  # header
        for line in f:
            line = _strip_ansi(line).strip()
            parts = line.split(",", 3)
            if len(parts) == 4:
                try:
                    stats_records.append([float(parts[0]), parts[1], parts[2], parts[3]])
                except ValueError:
                    continue
    c1_stats = aggregate_stats(stats_records, "c1")
    collector_stats = aggregate_stats(stats_records, "collector")

    summary["proxy"] = proxy_agg
    summary["collector_log_counts"] = log_counts
    summary["onos_requests_clickhouse"] = {
        "per_cycle": onos_requests_agg["per_cycle"],
        "total_delta_in_window": onos_requests_agg["total_delta_in_window"],
        "error": ch_error,
        "temporality": "cumulative (deltas computed)",
    }
    summary["karaf_cli_derived"] = {
        "total": round(onos_requests_agg["total_delta_in_window"]
                       - proxy_agg["total_calls"], 1),
        "method": "sdn.onos.requests total delta minus proxy total calls "
                  "(the counter increments once per Karaf CLI invocation)",
    }
    summary["cycle_stats"] = log_cycle_stats(collector_log, t0, t1)
    summary["karaf_cli"] = {"counts_in_window": karaf_counts,
                            "total": len(karaf_events)}
    summary["onos_stats"] = c1_stats
    summary["collector_stats"] = collector_stats
    summary["proxy_sanity_total_calls"] = proxy_agg["total_calls"]
    summary["reaggregated"] = True
    with open(summary_path, "w") as f:
        json.dump(summary, f, indent=2)

    # report (same format as run_test)
    print(f"\n--- Source (a): counting proxy — calls per {BUCKET_S}s bucket ---")
    for cat, agg in sorted(proxy_agg["calls_per_bucket"].items()):
        print(f"  {cat:12s}: {agg['mean']} ± {agg['sd']}  (n={agg['n']} buckets)")
    print(f"  total calls in window: {proxy_agg['total_calls']}")
    print(f"--- Source (b): collector log lines in window ---")
    for name, agg in log_counts.items():
        print(f"  {name:12s}: total={agg['total_in_window']}  "
              f"per cycle={agg['per_cycle']['mean']} ± {agg['per_cycle']['sd']}")
    print(f"--- Source (b): sdn.onos.requests deltas (ClickHouse) ---")
    pc = onos_requests_agg["per_cycle"]
    print(f"  per cycle: {pc['mean']} ± {pc['sd']}  (n={pc['n']})"
          + (f"  ERROR: {ch_error}" if ch_error else ""))
    print(f"--- Karaf CLI (docker events, exec_create on c1) ---")
    for kind, n in sorted(karaf_counts.items()):
        print(f"  {kind:22s}: {n}")
    print(f"--- ONOS (c1) docker stats ---")
    print(f"  CPU: {c1_stats['cpu_perc']['mean']}% ± {c1_stats['cpu_perc']['sd']}% "
          f"(n={c1_stats['cpu_perc']['n']})")
    print(f"  mem: {c1_stats['mem_first']} -> {c1_stats['mem_last']}")
    print(f"\nsummary.json rebuilt: {summary_path}")


# ─── Plot phase ──────────────────────────────────────────────────────────────

CAT_LABELS = {
    "devices": "Descoberta\nde dispositivos",
    "links": "Descoberta\nde enlaces",
    "port_stats": "Estatísticas\nde porta (REST)",
    "port_map": "Mapa de portas\n(REST)",
    "flows": "Fluxos",
    "karaf_link_latencies": "CLI Karaf\n(link-latencies)",
}
CAT_ORDER = ["devices", "links", "port_stats", "port_map", "flows",
             "karaf_link_latencies"]


def cpu_bucket_stats(csv_path: str, t0: float, t1: float,
                     bucket_s: int = BUCKET_S) -> dict | None:
    """CPU stats for c1 from the saved docker_stats.csv — SINGLE SOURCE for
    the 07b plot legend and the 07_analysis.md numbers (written into each
    window's summary.json by --cpu-stats).

    Bucket statistic: MEAN of the raw samples in each bucket_s window
    (time-weighting within the bucket; the samples come in ~4/s bursts).
    Primary measure = mean of the bucket values (total cost ~ CPU consumed
    per second); typical level = median and IQR of the RAW samples. The
    per-bucket MEDIAN is deliberately NOT reported: with a ~9.9 s bimodal
    cycle (idle ~20% vs Karaf JVM spikes ~200-400%) against 5 s buckets it
    flips between modes with the bucket alignment (2.29 s of offset changed
    the baseline median from 126.4% to 70.5%).
    """
    series = []
    with open(csv_path) as f:
        next(f)  # header
        for line in f:
            p = line.rstrip("\n").split(",")
            if len(p) < 3 or p[1] != "c1":
                continue
            t = float(p[0])
            if t0 <= t <= t1:
                series.append((t - t0, float(p[2].rstrip("%"))))
    if not series:
        return None
    series.sort()
    buckets: dict[int, list[float]] = {}
    for t, v in series:  # t is RELATIVE to t0 — buckets aligned to the window
        buckets.setdefault(int(t // bucket_s), []).append(v)
    bvals = [statistics.mean(buckets[b]) for b in sorted(buckets)]
    raw = [v for _, v in series]
    rq = statistics.quantiles(raw, n=4)
    tw = sum(v * (series[i][0] - series[i - 1][0])
             for i, (t, v) in enumerate(series) if i > 0) / \
        (series[-1][0] - series[0][0])
    return {
        "bucket_s": bucket_s,
        "bucket_statistic": "mean of raw samples per bucket",
        "n_samples": len(raw),
        "n_buckets": len(bvals),
        "bucket_values": [round(v, 2) for v in bvals],
        "bucket_mean": round(statistics.mean(bvals), 1),
        "time_weighted_mean": round(tw, 1),
        "raw_median": round(statistics.median(raw), 1),
        "raw_iqr": [round(rq[0], 1), round(rq[2], 1)],
        "raw_mean": round(statistics.mean(raw), 1),
        "raw_max": round(max(raw), 1),
    }


def load_summaries() -> dict:
    if not os.path.isdir(RESULTS_DIR):
        return {}
    out = {}
    for label in sorted(os.listdir(RESULTS_DIR)):
        p = os.path.join(RESULTS_DIR, label, "summary.json")
        if os.path.exists(p):
            with open(p) as f:
                out[label] = json.load(f)
    return out


def _save(name: str):
    """Save 300 dpi PNG + PDF."""
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    png = os.path.join(OUTPUT_DIR, f"{name}.png")
    pdf = os.path.join(OUTPUT_DIR, f"{name}.pdf")
    plt.savefig(png, dpi=300, bbox_inches="tight")
    plt.savefig(pdf, bbox_inches="tight")
    plt.close()
    print(f"Chart saved: {png}")
    print(f"Chart saved: {pdf}")


def _fig_text_overlaps(fig, name, max_print=10):
    """Imprime pares de textos cujos bboxes se sobrepõem (área > 4 px²)."""
    fig.canvas.draw()
    r = fig.canvas.get_renderer()
    items = []
    for ax in fig.axes:
        for a in ax.texts + ax.get_xticklabels() + ax.get_yticklabels():
            if a.get_text():
                items.append((a, a.get_window_extent(r)))
        for lbl in (ax.xaxis.label, ax.yaxis.label):
            if lbl.get_text():
                items.append((lbl, lbl.get_window_extent(r)))
    for leg in fig.legends:
        for a in leg.get_texts():
            items.append((a, a.get_window_extent(r)))
    n = 0
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            bb1, bb2 = items[i][1], items[j][1]
            if bb1.overlaps(bb2):
                w = min(bb1.x1, bb2.x1) - max(bb1.x0, bb2.x0)
                h = min(bb1.y1, bb2.y1) - max(bb1.y0, bb2.y0)
                if w * h > 4:
                    print(f"SOBREPOE em {name}: "
                          f"'{items[i][0].get_text()[:22]}' x "
                          f"'{items[j][0].get_text()[:22]}' "
                          f"({w:.0f}x{h:.0f} px)")
                    n += 1
                    if n >= max_print:
                        return


def _check_artists(fig, name):
    """Falha se algum axes não tem artistas plotados; imprime contagens."""
    for ax in fig.axes:
        n = len(ax.lines) + len(ax.containers) + len(ax.patches) \
            + len(ax.collections)
        print(f"  [artistas] {name}: {n} plotados, {len(ax.texts)} textos")
        if n == 0:
            raise RuntimeError(f"{name}: axes sem artistas plotados")


def _save_thesis(fig, base, name):
    """Salva PNG 300 dpi + PDF e roda as checagens de texto/artistas."""
    for ext in ("png", "pdf"):
        path = os.path.join(OUTPUT_DIR, f"{base}.{ext}")
        fig.savefig(path, dpi=300)
        print(f"Chart saved: {path}")
    _check_artists(fig, name)
    _fig_text_overlaps(fig, name)


def plot_charts():
    summaries = load_summaries()
    if len(summaries) < 1:
        print("ERROR: no results found. Run --run first.")
        return
    labels = list(summaries.keys())
    print(f"Found results for: {labels}")
    # cores consistentes: Centralized collector = laranja; Kafka direct =
    # azul (2ª janela = azul claro, mesma arquitetura)
    colors = {"baseline": "#E65100", "current": "#1565C0",
              "current_run1": "#64B5F6"}
    # rótulos SEM nomes internos (commit/branch/uptime ficam no Setup)
    pt_labels = {"baseline": "Centralized collector",
                 "current": "Kafka direct",
                 "current_run1": "Kafka direct (2ª janela)"}

    def _pt(label):
        return pt_labels.get(label, label)

    def _color(label):
        return colors.get(label, "#9E9E9E")

    # ── dados 07a: chamadas por ciclo (ciclos COMPLETOS na janela) ──
    import numpy as np
    per_label_calls = {}
    for label in labels:
        s = summaries[label]
        starts = []
        with open(os.path.join(RESULTS_DIR, label, "collector.log"),
                  errors="replace") as f:
            for line in f:
                parts = line.split(" ", 1)
                if len(parts) < 2 or "--- cycle" not in line:
                    continue
                try:
                    ts = _parse_docker_ts(parts[0])
                except Exception:
                    continue
                starts.append(ts)
        t0w, t1w = s["window"]["t0"], s["window"]["t1"]
        idx = [k for k, t in enumerate(starts) if t0w <= t <= t1w]
        complete = [k for k in idx
                    if k + 1 < len(starts) and starts[k + 1] <= t1w]
        n_cycles = len(complete) or 1
        totals = {cat: 0 for cat in CAT_ORDER}
        spans = [(starts[k], starts[k + 1]) for k in complete]
        with open(os.path.join(RESULTS_DIR, label, "proxy_log.jsonl")) as f:
            for line in f:
                rec = json.loads(line)
                if rec.get("error"):
                    continue
                if not any(a <= rec["ts"] < b for a, b in spans):
                    continue
                cat = categorize_path(rec.get("path", ""))
                if cat in totals:
                    totals[cat] += 1
        with open(os.path.join(RESULTS_DIR, label, "karaf_events.json")) as f:
            for ev in json.load(f):
                if any(a <= ev["ts"] < b for a, b in spans):
                    totals["karaf_link_latencies"] += 1
        per_label_calls[label] = ([totals[c] / n_cycles for c in CAT_ORDER],
                                  n_cycles)

    short_cat = {"devices": "Dispositivos", "links": "Enlaces",
                 "port_stats": "Estat. de porta", "port_map": "Mapa de portas",
                 "flows": "Fluxos", "karaf_link_latencies": "Karaf CLI"}

    def draw_07a(ax):
        # barras HORIZONTAIS: nomes das categorias no eixo y (sem sobreposição
        # de rótulos, que era inevível com 6 grupos x 3 séries em 6,3 in)
        y = np.arange(len(CAT_ORDER))
        height = max(0.8 / len(labels), 0.2)
        for i, label in enumerate(labels):
            per_cycle, _ = per_label_calls[label]
            offset = (i - len(labels) / 2 + 0.5) * height
            ax.barh(y + offset, per_cycle, height, label=_pt(label),
                    color=_color(label), edgecolor="white")
            # valores por barra omitidos: barras adjacentes da mesma
            # categoria têm valores iguais (ex. 1/1, 4/4) e os rótulos
            # se tocavam; os números exatos estão na tabela do 07_analysis
        ax.set_xlabel("Chamadas ao ONOS por ciclo", fontsize=9)
        ax.set_yticks(y)
        ax.set_yticklabels([short_cat.get(c, c) for c in CAT_ORDER],
                           fontsize=9)
        ax.tick_params(axis="x", labelsize=9)
        ax.set_xlim(0, None)

    # 07a: figura única em formato de figura (6,3 in, sem título, legenda abaixo)
    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    draw_07a(ax)
    fig.legend(*ax.get_legend_handles_labels(), loc="outside lower center",
               ncols=3, fontsize=9, frameon=False)
    _save_thesis(fig, "07a_collector_api_reduction", "07a")
    plt.close(fig)

    # ── dados 07b: volume REST + CPU do ONOS ──
    rest_bps = []
    cpu_series = {}
    cpu_stats = {}
    for label in labels:
        s = summaries[label]
        proxy_path = os.path.join(RESULTS_DIR, label, "proxy_log.jsonl")
        per_b = [0.0] * s["proxy"]["n_buckets"]
        with open(proxy_path) as f:
            for line in f:
                rec = json.loads(line)
                if rec.get("error"):
                    continue
                if not (s["window"]["t0"] <= rec["ts"] <= s["window"]["t1"]):
                    continue
                b = int((rec["ts"] - s["window"]["t0"]) // s["bucket_s"])
                if 0 <= b < len(per_b):
                    per_b[b] += rec["resp_bytes"]
        agg = mean_sd(per_b)
        rest_bps.append(agg["mean"] / BUCKET_S)
        t0 = s["window"]["t0"]
        series = []
        with open(os.path.join(RESULTS_DIR, label, "docker_stats.csv")) as f:
            next(f)
            for line in f:
                parts = line.rstrip("\n").split(",")
                if len(parts) < 3 or parts[1] != "c1":
                    continue
                t = float(parts[0])
                if t0 <= t <= s["window"]["t1"]:
                    series.append((t - t0, float(parts[2].rstrip("%"))))
        series.sort()
        cpu_series[label] = series
        cpu_stats[label] = s.get("cpu_bucket_stats") or cpu_bucket_stats(
            os.path.join(RESULTS_DIR, label, "docker_stats.csv"),
            t0, s["window"]["t1"])

    short_xt = {"baseline": "Centralized\ncollector",
                "current": "Kafka direct\n(pareado)",
                "current_run1": "Kafka direct\n(2ª janela)"}

    def draw_07b_bytes(ax, legend_long=False):
        for i, label in enumerate(labels):
            ax.bar(i, rest_bps[i], color=_color(label), edgecolor="white",
                   label=_pt(label))
            ax.text(i, rest_bps[i] * 0.5, f"{rest_bps[i]:.0f} B/s",
                    ha="center", va="center", fontsize=9)
        ax.set_ylabel("Bytes REST lidos do ONOS por segundo", fontsize=9)
        ax.set_xticks(range(len(labels)))
        ax.set_xticklabels([short_xt.get(l, l) for l in labels], fontsize=9)
        ax.tick_params(axis="y", labelsize=9)

    def draw_07b_cpu(ax, legend_short=False):
        for label in labels:
            series = cpu_series[label]
            if not series:
                continue
            xs, ys = zip(*series)
            stats = cpu_stats[label]
            buckets = {}
            for t, v in series:  # relativo a t0: buckets 0..300 s
                buckets.setdefault(int(t // BUCKET_S), []).append(v)
            bxs = sorted(buckets)
            bvals = [statistics.mean(buckets[b]) for b in bxs]
            if legend_short:
                lbl = (f"{_pt(label)} — média {stats['bucket_mean']:.1f} %")
            else:
                lbl = (f"{_pt(label)} — média {stats['bucket_mean']:.1f}% "
                       f"(custo total); amostras brutas: mediana "
                       f"{stats['raw_median']:.1f}% "
                       f"(IIQ {stats['raw_iqr'][0]:.0f}–"
                       f"{stats['raw_iqr'][1]:.0f}%)")
            ax.plot([b * BUCKET_S + BUCKET_S / 2 for b in bxs], bvals,
                    linewidth=1.8, color=_color(label), label=lbl)
            ax.plot(xs, ys, linewidth=0.5, alpha=0.30, color=_color(label))
            ax.axhline(stats["bucket_mean"], color=_color(label),
                       linestyle=":", linewidth=1, alpha=0.9)
        ax.set_ylabel("CPU do contêiner do ONOS (c1), %", fontsize=9)
        ax.set_xlabel("tempo na janela (s); linha fina = amostras brutas",
                      fontsize=9)
        ax.tick_params(labelsize=9)

    # 07b combinada (mantida; só os rótulos mudaram)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(14, 5.5))
    draw_07b_bytes(ax1)
    draw_07b_cpu(ax2)
    ax1.set_title("Volume de respostas REST (bytes/s)")
    ax2.set_title(f"CPU do ONOS — média por janela de {BUCKET_S} s")
    ax1.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.32),
               frameon=False)
    ax2.legend(fontsize=8, loc="upper center", bbox_to_anchor=(0.5, -0.32),
               frameon=False)
    fig.tight_layout()
    _save_thesis(fig, "07b_onos_rest_volume_cpu", "07b combinada")
    plt.close(fig)

    # 07b_a / 07b_b: figuras individuais em formato de figura (sem título)
    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    draw_07b_bytes(ax)
    fig.legend(*ax.get_legend_handles_labels(), loc="outside lower center",
               ncols=3, fontsize=9, frameon=False)
    _save_thesis(fig, "07b_onos_rest_volume_cpu_a", "07b_a")
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    draw_07b_cpu(ax, legend_short=True)
    fig.legend(*ax.get_legend_handles_labels(), loc="outside lower center",
               ncols=1, fontsize=9, frameon=False)
    _save_thesis(fig, "07b_onos_rest_volume_cpu_b", "07b_b")
    plt.close(fig)

    print(f"\nCharts saved to {OUTPUT_DIR}/")


# ─── CLI ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--run" in sys.argv:
        def arg(name, default=None):
            if name in sys.argv:
                return sys.argv[sys.argv.index(name) + 1]
            return default
        label = arg("--label")
        commit = arg("--source-commit")
        if not label or not commit:
            print("ERROR: --run requires --label and --source-commit")
            sys.exit(1)
        repo = arg("--source-repo", os.getcwd())
        window = int(arg("--window", "300"))
        run_test(label, commit, repo, window)
    elif "--reaggregate" in sys.argv:
        reaggregate(sys.argv[sys.argv.index("--reaggregate") + 1])
    elif "--cpu-stats" in sys.argv:
        # SINGLE SOURCE: write cpu_bucket_stats into every window's
        # summary.json (used by --plot and by 07_analysis.md; no rerun)
        for label in sorted(os.listdir(RESULTS_DIR)):
            sp = os.path.join(RESULTS_DIR, label, "summary.json")
            if not os.path.exists(sp):
                continue
            with open(sp) as f:
                summ = json.load(f)
            st = cpu_bucket_stats(
                os.path.join(RESULTS_DIR, label, "docker_stats.csv"),
                summ["window"]["t0"], summ["window"]["t1"])
            if st is None:
                print(f"{label}: no c1 samples — skipped")
                continue
            summ["cpu_bucket_stats"] = st
            with open(sp, "w") as f:
                json.dump(summ, f, indent=2)
            print(f"{label}: bucket_mean={st['bucket_mean']}% "
                  f"(time-weighted {st['time_weighted_mean']}%) | "
                  f"raw median {st['raw_median']}% "
                  f"(IIQ {st['raw_iqr'][0]}-{st['raw_iqr'][1]}), "
                  f"mean {st['raw_mean']}%, max {st['raw_max']}%")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage:")
        print("  python 07_onos_api_reduction.py --run --label <name> "
              "--source-commit <sha> [--source-repo <path>] [--window 300]")
        print("  python 07_onos_api_reduction.py --plot")
