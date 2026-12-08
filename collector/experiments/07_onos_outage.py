"""
Chart 7 — Step 3: ONOS-outage resilience of the telemetry chain (current code)

Stops the ONOS container (c1) for 90 s and measures which metric types keep
producing NEW data in ClickHouse during the outage, and how long each takes
to recover after ONOS returns.

Measurement notes (verified against this stack):
- OTel re-exports every instrument each export interval (cumulative
  temporality for counters), so ROW counts stay constant even when no new
  data is produced. Freshness is therefore measured as VALUE changes:
  per series, consecutive-export deltas (counters: delta > 0; gauges:
  value changed). Both rows and new-data are saved and plotted.
- sdn.onos.requests increments BEFORE the REST call is made, so its deltas
  count ATTEMPTS (they continue during the outage; the calls fail).
- Rerun 2026-10-31 (healthy topology, N=3): port/throughput series ARE present
  (gNMI port counters), and continuous iperf3 traffic (cl0->ds0, fixed
  20 Mbit/s) keeps flow/port counters changing. Forwarding during the outage
  is provided by experimenter-installed manual flows (appId
  org.onosproject.rest, priority 400) — the intent deploy is blocked by a
  pre-existing deployer bug (see analysis). ONOS wipes those flows when it
  reconciles the switch tables after a restart (survival test 2026-10-31),
  so they are reinstalled at the start of every rep AND right after ONOS
  returns (recorded in the rep data).

--run assumes the REIN stack is up (scenario.py up). For each repetition:
  1. restarts the collector with default env (no proxy)
  2. waits for collector cycles + 75 s of baseline data
  3. records t_stop_cmd, `docker stop -t 30 c1`, records t_stopped
  4. sleeps 90 s (outage)
  5. records t_start_cmd, `docker start c1` (also in a finally block),
     records t_started
  6. restores the mode-1 app state (openflow via scenario.py REST helpers;
     proxyarp/fwd via Karaf SSH with retries, same commands as
     create_n_run.py)
  7. sleeps 120 s (+15 s drain) and queries ClickHouse
  8. saves RAW per-second per-series rows per metric type, from 60 s before
     the stop command to 120 s after the start command, plus all timestamps

--plot: rows and new-data per 5 s bucket per metric type vs time relative
to the outage, outage window shaded; recovery time per metric type.

Usage:
  python 07_onos_outage.py --run [--reps 3] [--outage 90]
  python 07_onos_outage.py --summarize   # summary.json from rep_N.json on disk (no rerun)
  python 07_onos_outage.py --plot
"""
import glob
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

import requests

from _utils import (
    ch_query, docker_cmd, wait_for_clickhouse,
    setup_matplotlib, OUTPUT_DIR,
)
import scenario

plt = setup_matplotlib()

RESULTS_DIR = os.path.join(OUTPUT_DIR, "results", "07_outage")
ONOS_URL = scenario.ONOS_URL
ONOS_AUTH = scenario.ONOS_AUTH

# metric type -> (table, MetricName, kind)  kind: "sum" (cumulative counter)
# or "gauge" (instantaneous value)
METRICS = {
    "latency":       ("otel_metrics_gauge", "sdn.link.latency", "gauge"),
    "throughput":    ("otel_metrics_gauge", "sdn.port.throughput", "gauge"),
    "port_bytes":    ("otel_metrics_sum",   "sdn.port.bytes", "sum"),
    "port_packets":  ("otel_metrics_sum",   "sdn.port.packets", "sum"),
    "flow_bytes":    ("otel_metrics_sum",   "sdn.flow.bytes", "sum"),
    "flow_packets":  ("otel_metrics_sum",   "sdn.flow.packets", "sum"),
    "onos_requests": ("otel_metrics_sum",   "sdn.onos.requests", "sum"),
}

METRIC_LABELS = {
    "latency": "Latência do enlace",
    "throughput": "Vazão da porta",
    "port_bytes": "Bytes da porta",
    "port_packets": "Pacotes da porta",
    "flow_bytes": "Bytes de fluxo",
    "flow_packets": "Pacotes de fluxo",
    "onos_requests": "Tentativas ao ONOS",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def onos_ip() -> str:
    r = docker_cmd("inspect", "-f",
                   "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", "c1")
    return r.stdout.strip()


def karaf_ssh(command: str) -> tuple[int, str]:
    """Run a Karaf CLI command via SSH (same mechanism as create_n_run.py)."""
    import paramiko
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        ssh.connect(onos_ip(), port=8101, username="karaf", password="karaf")
        _stdin, stdout, stderr = ssh.exec_command(command)
        out = stdout.read().decode()
        err = stderr.read().decode()
        return 0, out + err
    except Exception as e:
        return 1, str(e)
    finally:
        ssh.close()


def restore_onos_apps() -> dict:
    """Restore the mode-1 app state after an ONOS restart.

    Mode 1 (cdn-qoe) state, as set by create_n_run.py: openflow ACTIVE,
    fwd DEACTIVATED, proxyarp ACTIVE. openflow is handled by
    scenario.wait_onos_ready(); proxyarp is activated via the ONOS REST
    API (same mechanism as scenario.activate_openflow — the Karaf SSH
    path used by create_n_run.py is flaky, "No existing session").
    """
    actions = {}
    if not scenario.onos_app_active("org.onosproject.proxyarp"):
        attempts = []
        for i in range(3):
            try:
                requests.post(
                    f"{ONOS_URL}/applications/org.onosproject.proxyarp/active",
                    auth=ONOS_AUTH, timeout=10)
            except Exception as e:
                attempts.append({"attempt": i + 1, "error": str(e)[:200]})
                time.sleep(5)
                continue
            time.sleep(2)
            active = scenario.onos_app_active("org.onosproject.proxyarp")
            attempts.append({"attempt": i + 1, "active_after": active})
            if active:
                break
        actions["activate_proxyarp"] = {
            "method": "ONOS REST POST /applications/org.onosproject.proxyarp/active",
            "attempts": attempts,
            "active_after": scenario.onos_app_active("org.onosproject.proxyarp"),
        }
    else:
        actions["activate_proxyarp"] = "already active"
    if scenario.onos_app_active("org.onosproject.fwd"):
        rc, out = karaf_ssh("app deactivate org.onosproject.fwd")
        actions["deactivate_fwd"] = {"rc": rc, "output": out.strip()[:200]}
    else:
        actions["deactivate_fwd"] = "already inactive"
    return actions


def restart_collector_default() -> None:
    """Recreate the collector with default env (no proxy)."""
    docker_cmd("rm", "-f", "collector")
    r = subprocess.run(
        ["docker", "run", "-d", "--name", "collector",
         "--network", "host",
         "-v", "/var/run/docker.sock:/var/run/docker.sock",
         "rein_collector"],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        raise RuntimeError(f"docker run collector failed: {r.stderr}")


def wait_collector_cycles(min_cycles: int = 2, timeout: int = 120) -> bool:
    print("  waiting for collector cycles...", end=" ", flush=True)
    start = time.time()
    while time.time() - start < timeout:
        r = docker_cmd("logs", "collector")
        # Python logging writes to stderr — count both streams
        if (r.stdout + r.stderr).count("--- cycle") >= min_cycles:
            print("OK")
            return True
        time.sleep(3)
    print("TIMEOUT")
    return False


def query_metric_raw(table: str, metric: str, t_from: int, t_to: int) -> list[dict]:
    """RAW per-second per-series rows for one metric type.

    Returns rows {t, attrs, c, v}: per (second, series) the row count and
    the series value at that second (max within the second).
    """
    return ch_query(
        f"SELECT toUnixTimestamp(TimeUnix) AS t, "
        f"Attributes AS attrs, count() AS c, max(Value) AS v "
        f"FROM {table} "
        f"WHERE MetricName = '{metric}' "
        f"AND toUnixTimestamp(TimeUnix) >= {t_from} "
        f"AND toUnixTimestamp(TimeUnix) <= {t_to} "
        f"GROUP BY t, attrs ORDER BY t"
    )


def derive_per_second(raw: list[dict], kind: str) -> dict[int, dict]:
    """Per second: row count and NEW-DATA event count.

    New data per series = change between consecutive exports of that
    series: counters (kind='sum', cumulative): delta > 0; gauges: value
    changed. Attributed to the later export's second.
    """
    rows_per_s: dict[int, int] = {}
    series: dict[str, list[tuple[int, float]]] = {}
    for row in raw:
        t = int(float(row["t"]))
        key = json.dumps(row["attrs"], sort_keys=True)
        rows_per_s[t] = rows_per_s.get(t, 0) + int(row["c"])
        series.setdefault(key, []).append((t, float(row["v"])))
    new_per_s: dict[int, int] = {}
    for pts in series.values():
        pts.sort()
        for (ta, va), (tb, vb) in zip(pts, pts[1:]):
            if kind == "sum":
                if vb - va > 0:
                    new_per_s[tb] = new_per_s.get(tb, 0) + 1
            else:  # gauge
                if vb != va:
                    new_per_s[tb] = new_per_s.get(tb, 0) + 1
    return {"rows": rows_per_s, "new_data": new_per_s}


def bucketize(per_second: dict[int, int], t_ref: float, bucket_s: int = 5) -> dict[int, int]:
    out: dict[int, int] = {}
    for t, v in per_second.items():
        b = int((t - t_ref) // bucket_s)
        out[b] = out.get(b, 0) + v
    return out


def analyze_rep(rep: dict) -> dict:
    """Per metric: pre-outage baseline, behaviour during the outage,
    recovery time. Recovery = first 5 s bucket at/after t_started whose
    new-data count reaches 50% of the pre-outage per-bucket mean."""
    t_stop = rep["timestamps"]["t_stop_cmd"]
    t_started = rep["timestamps"]["t_started"]
    out_from = rep["timestamps"]["t_stop_cmd"]
    out_to = rep["timestamps"]["t_start_cmd"]
    result = {}
    for key, agg in rep["buckets_5s"].items():
        rows = {int(b): v for b, v in agg["rows"].items()}
        new = {int(b): v for b, v in agg["new_data"].items()}
        pre_rows = [rows.get(b, 0) for b in range(-12, 0)]
        pre_new = [new.get(b, 0) for b in range(-12, 0)]
        pre_rows_mean = sum(pre_rows) / len(pre_rows)
        pre_new_mean = sum(pre_new) / len(pre_new)
        during_buckets = [b for b in rows if 0 <= b * 5 < out_to - out_from]
        during_new = sum(1 for b in during_buckets if new.get(b, 0) > 0)
        during_rows = sum(1 for b in during_buckets if rows.get(b, 0) > 0)
        recovery = None
        if pre_new_mean > 0:
            for b in sorted(new):
                ts = t_stop + b * 5
                if ts >= t_started and new[b] >= 0.5 * pre_new_mean:
                    recovery = round(ts - t_started, 1)
                    break
        result[key] = {
            "pre_rows_per_5s": round(pre_rows_mean, 2),
            "pre_new_data_per_5s": round(pre_new_mean, 2),
            "buckets_with_rows_during_outage": during_rows,
            "buckets_with_new_data_during_outage": during_new,
            "outage_buckets_total": len(during_buckets),
            "recovery_s_after_onos_start": recovery,
        }
    return result


# ─── Compact summary (--summarize) ───────────────────────────────────────────
# Builds small, safe-to-read summary_rep_N.json + summary.json from the raw
# rep_N.json ALREADY ON DISK (no rerun, no queries). Existence-guarded: never
# opens an existing file for writing; raw files are only ever read.

IPERF_INTERVAL_RE = re.compile(
    r"([\d.]+)-([\d.]+)\s+sec\s+[\d.]+\s+[KMGT]?Bytes\s+"
    r"([\d.]+)\s*([KMGT]?)bits/sec")
IPERF_END_RE = re.compile(r"([\d.]+)-([\d.]+)\s+sec")
UNIT_TO_MBIT = {"": 1e-6, "K": 1e-3, "M": 1.0, "G": 1e3, "T": 1e6}


def parse_iperf_intervals(log_path: str):
    """Return (t0, intervals, anchor). Intervals are (t_start, t_end, mbit_s)
    in ABSOLUTE epoch seconds. The iperf log has no wall-clock stamps, so
    interval 0 is anchored at file mtime minus the run's total duration
    (mtime = when the final summary line was written at client termination).
    sender/receiver summary lines are excluded from bitrate samples but set
    the total duration."""
    intervals = []
    last_end = 0.0
    with open(log_path) as f:
        for line in f:
            end = IPERF_END_RE.search(line)
            if end:
                last_end = max(last_end, float(end.group(2)))
            if "sender" in line or "receiver" in line:
                continue
            m = IPERF_INTERVAL_RE.search(line)
            if m:
                s, e = float(m.group(1)), float(m.group(2))
                mbit = float(m.group(3)) * UNIT_TO_MBIT[m.group(4)]
                intervals.append((s, e, mbit))
    if not intervals:
        return None, [], None
    mtime = os.path.getmtime(log_path)
    t0 = mtime - last_end
    anchor = {
        "method": "file mtime minus total duration (final summary line)",
        "mtime_epoch": round(mtime, 3),
        "total_duration_s": last_end,
        "t0_epoch": round(t0, 3),
        "uncertainty": "±2 s (assumes mtime == write of the final summary "
                       "line); validated against the outage/wipe windows in "
                       "iperf_zero_alignment",
    }
    return t0, [(t0 + s, t0 + e, mb) for s, e, mb in intervals], anchor


WEAK_SIGNAL = {"latency"}          # 2-3 changed values / 60 s pre-outage
ONOS_SOURCED = {"flow_bytes", "flow_packets"}  # flow stats read via ONOS


def summarize_rep(rep_data: dict, iperf_intervals: list) -> dict:
    """Compact per-rep summary (v2). Per MetricName (attributes aggregated
    by metric type): rows and changed-value counts per phase (pre / outage
    command window [t_stop_cmd, t_start_cmd] / post), last fresh timestamp
    before the outage, first fresh after docker start, and recovery —
    computed ONLY for series with no fresh values during the EFFECTIVE
    downtime [t_stopped, t_started] (docker stop returned -> docker start
    returned, docker-CLI sourced; the daemon's 'die' event was NOT available
    — event buffer no longer covered the run — and no proxy log exists for
    07c, so the effective window is 'não verificado' against daemon events).
    Recovery times are relative to the docker start command (t_start_cmd).
    sdn.link.latency is a WEAK signal and is excluded from freshness and
    recovery claims (reported as rows per phase only)."""
    ts = rep_data["timestamps"]
    t_stop = ts["t_stop_cmd"]
    t_stopped = ts["t_stopped"]
    t_start_cmd = ts["t_start_cmd"]
    t_started = ts["t_started"]
    pre_s, post_s = rep_data["pre_s"], rep_data["post_s"]
    t_flows_post = rep_data["manual_flows"]["post_restore"]["t"]
    phases = {
        "pre": (t_stop - pre_s, t_stop),
        "outage": (t_stop, t_start_cmd),
        "post": (t_started, t_started + post_s),
    }
    series_out = {}
    for key, (table, metric, kind) in METRICS.items():
        raw = rep_data["raw_per_second_series"][key]
        per_second = derive_per_second(raw, kind)
        rows, new = per_second["rows"], per_second["new_data"]
        phase_counts = {}
        for name, (a, b) in phases.items():
            phase_counts[name] = {
                "rows": sum(v for t, v in rows.items() if a <= t < b),
                "changed_values": sum(v for t, v in new.items() if a <= t < b),
            }
        pre_fresh = sorted(t for t, v in new.items() if t < t_stop and v > 0)
        during = sorted(t for t, v in new.items()
                        if t_stop <= t < t_start_cmd and v > 0)
        post_fresh = sorted(t for t, v in new.items() if t >= t_started and v > 0)
        weak = key in WEAK_SIGNAL
        fresh_cmd_window = None if weak else bool(during)
        fresh_downtime = None if weak else any(
            t_stopped <= t < t_started for t, v in new.items() if v > 0)
        first_fresh = None
        if post_fresh:
            first_fresh = {
                "epoch": post_fresh[0],
                "s_after_docker_start_cmd": round(post_fresh[0] - t_start_cmd, 1),
                "s_after_t_started": round(post_fresh[0] - t_started, 1),
            }
        # recovery: same 5 s-bucket / 50%-of-pre-mean rule as analyze_rep,
        # buckets aligned to t_stop — ONLY for series that stopped; times
        # relative to the docker start command
        recovery, status = None, None
        if weak:
            status = "weak_signal_excluded"
        elif not fresh_downtime:
            buckets = bucketize(new, t_stop)
            pre_mean = phase_counts["pre"]["changed_values"] / (pre_s / 5)
            rec_bucket = None
            if pre_mean > 0:
                for b in sorted(buckets):
                    t_b = t_stop + b * 5
                    if t_b >= t_started and buckets[b] >= 0.5 * pre_mean:
                        rec_bucket = t_b
                        break
            if rec_bucket is None:
                status = "not_recovered_in_window"
            else:
                status = "recovered"
                recovery = round(rec_bucket - t_start_cmd, 1)
        else:
            status = "never_stopped"
        # topology as seen by telemetry (no external verify was logged)
        attr_sets = {json.dumps(r["attrs"], sort_keys=True) for r in raw}
        devices = set()
        for r in raw:
            for k, v in r["attrs"].items():
                if "device" in k:
                    devices.add(v)
        series_out[metric] = {
            "kind": kind,
            "source": ("gnmi" if key in ("throughput", "port_bytes",
                                         "port_packets")
                       else "onos_weak" if weak else "onos"),
            "weak_signal": weak,
            "n_series": len(attr_sets),
            "n_devices": len(devices),
            "rows_changed_per_phase": phase_counts,
            "fresh_data_during_command_window": fresh_cmd_window,
            "fresh_data_during_effective_downtime": fresh_downtime,
            "last_fresh_before_outage": {
                "epoch": pre_fresh[-1],
                "s_before_stop_cmd": round(t_stop - pre_fresh[-1], 1),
            } if pre_fresh else None,
            "last_fresh_during_outage": {
                "epoch": during[-1],
                "s_after_stop_cmd": round(during[-1] - t_stop, 1),
            } if during else None,
            "first_fresh_after_start": first_fresh,
            "recovery_status": status,
            "recovery_s_after_docker_start_cmd": recovery,
        }
    # ONOS recovery: docker start -> first ONOS-sourced fresh value
    onos_rec = [series_out[METRICS[k][1]]["first_fresh_after_start"]
                for k in ONOS_SOURCED]
    onos_rec = [ff["s_after_docker_start_cmd"] for ff in onos_rec if ff]
    # iperf per phase + zero intervals (rel. to stop cmd AND docker start)
    iperf_out = {"per_phase": {}, "zero_intervals": {}}
    if iperf_intervals:
        for name, (a, b) in phases.items():
            vals = [mb for s, e, mb in iperf_intervals if e > a and s < b]
            iperf_out["per_phase"][name] = {
                "mean_mbit_s": round(sum(vals) / len(vals), 2) if vals else None,
                "n_intervals": len(vals),
            }
        zeros = [s for s, e, mb in iperf_intervals
                 if mb < 0.01 and t_stop - 10 <= s < t_started + post_s]
        iperf_out["zero_intervals"] = {
            "rel_stop_cmd_s": [round(s - t_stop, 1) for s in zeros],
            "rel_docker_start_cmd_s": [round(s - t_start_cmd, 1) for s in zeros],
            "n_in_outage_window": sum(1 for s in zeros
                                      if t_stop <= s < t_start_cmd),
            "n_in_wipe_window_start_cmd_to_reinstall_plus_10s": sum(
                1 for s in zeros if t_start_cmd <= s < t_flows_post + 10),
            "wipe_window_note": ("end estendido até reinstall+10 s POST HOC, "
                                 "após observar o atraso de retomada do "
                                 "tráfego (~5-7 s após o reinstall)"),
            "mechanism": ("hipótese: o reconcile do ONOS removeu os fluxos "
                          "manuais (appId org.onosproject.rest) — verificação "
                          "no karaf.log/console do ONOS: não verificado (não "
                          "há logs de remoção por fluxo no nível INFO); pode "
                          "ser específico de fluxos instalados via esse appId"),
        }
    return {
        "rep": rep_data["rep"],
        "timestamps": ts,
        "windows_s": {"pre": pre_s, "outage": rep_data["outage_s"], "post": post_s},
        "phase_bounds_epoch": {k: [round(a, 1), round(b, 1)]
                               for k, (a, b) in phases.items()},
        "downtime_window_epoch": [round(t_stopped, 1), round(t_started, 1)],
        "downtime_window_source": ("docker CLI (docker stop retornou -> docker "
                                   "start retornou); evento 'die' do daemon: "
                                   "não verificado (buffer de docker events não "
                                   "cobre mais a janela do run; sem proxy log "
                                   "no 07c — collector com env default)"),
        "flows_reinstalled_at_epoch": round(t_flows_post, 1),
        "onos_recovery_s_after_docker_start_cmd": (
            round(min(onos_rec), 1) if onos_rec else None),
        "series": series_out,
        "iperf": iperf_out,
    }


def write_summaries(results_dir: str = RESULTS_DIR) -> None:
    """Create summary_rep_N.json + summary.json from the rep_N.json on disk.
    Prints at most a few lines; raw data is never printed or modified."""
    log_path = os.path.join(results_dir, "iperf_client.log")
    t0, iperf, anchor = None, [], None
    if os.path.exists(log_path):
        t0, iperf, anchor = parse_iperf_intervals(log_path)
    rep_paths = sorted(
        glob.glob(os.path.join(results_dir, "rep_*.json")),
        key=lambda p: int(re.search(r"rep_(\d+)\.json", p).group(1)))
    if not rep_paths:
        print("write_summaries: no rep_*.json found")
        return
    meta = {}
    meta_path = os.path.join(results_dir, "07_outage_results.json")
    if os.path.exists(meta_path):
        with open(meta_path) as f:
            m = json.load(f)
        meta = {k: m.get(k) for k in ("branch", "commit", "outage_s",
                                      "started_iso", "elapsed_s",
                                      "reps_completed")}
        meta["dirty"] = bool(m.get("dirty"))
    # dirty file list at summary time (may differ from run time)
    meta["dirty_files_at_summary"] = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True, text=True).stdout.splitlines()
    summaries = []
    for p in rep_paths:
        with open(p) as f:
            rep_data = json.load(f)
        s = summarize_rep(rep_data, iperf)
        out = os.path.join(results_dir, f"summary_rep_{s['rep']}.json")
        if os.path.exists(out):
            print(f"SKIP (exists, not overwritten): {os.path.basename(out)}")
        else:
            with open(out, "x") as f:
                json.dump(s, f, indent=2)
            print(f"wrote {os.path.basename(out)}")
        summaries.append(s)
    # flow series counts vs the earlier (degraded) round committed at HEAD:
    # the rerun on disk replaced it; HEAD still holds the old run
    def _series_counts(payload):
        out = []
        for rd in payload.get("reps", []):
            counts = {}
            for key, raw in rd.get("raw_per_second_series", {}).items():
                counts[key] = len({json.dumps(r["attrs"], sort_keys=True)
                                   for r in raw})
            out.append({"rep": rd.get("rep"), "n_series": counts})
        return out
    flow_counts = {"this_run_on_disk": [
        {"rep": s["rep"],
         "n_series": {k: v["n_series"] for k, v in s["series"].items()}}
        for s in summaries]}
    toplevel = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True).stdout.strip()
    rel = os.path.relpath(meta_path, toplevel) if toplevel and meta else None
    head = (subprocess.run(["git", "show", f"HEAD:{rel}"],
                           capture_output=True, text=True)
            if rel else None)
    if head is not None and head.returncode == 0 and head.stdout.strip():
        try:
            flow_counts["head_committed_earlier_round"] = _series_counts(
                json.loads(head.stdout))
        except json.JSONDecodeError:
            flow_counts["head_committed_earlier_round"] = "não disponível"
    else:
        flow_counts["head_committed_earlier_round"] = "não disponível"
    # anchor validation: every zero interval must fall inside some rep's
    # outage window [t_stop_cmd, t_start_cmd] or wipe window
    # [t_start_cmd, flows_reinstalled_at + 10 s] (end extended POST HOC to
    # cover the traffic-resumption delay); otherwise "não verificado"
    windows = []
    for s in summaries:
        ts = s["timestamps"]
        windows.append((ts["t_stop_cmd"], ts["t_start_cmd"]))
        windows.append((ts["t_start_cmd"],
                        s["flows_reinstalled_at_epoch"] + 10))
    zeros = [s for s, e, mb in iperf if mb < 0.01] if iperf else []
    unexplained = [round(z, 1) for z in zeros
                   if not any(a - 5 <= z < b + 5 for a, b in windows)]
    alignment = {
        "n_zero_intervals_total": len(zeros),
        "n_unexplained": len(unexplained),
        "unexplained_epochs": unexplained[:10],
        "mechanism_check": ("karaf.log e console do ONOS não registram "
                            "remoção por fluxo no nível INFO — mecanismo de "
                            "wipe pelo reconcile permanece HIPÓTESE, não "
                            "verificado; pode ser específico de fluxos com "
                            "appId org.onosproject.rest"),
        "verdict": ("verificado — todos os intervalos com ~0 Mbit/s caem em "
                    "janelas de outage ou de wipe de fluxos (reinstall+10 s, "
                    "janela post hoc)"
                    if zeros and not unexplained else
                    "não verificado — não atribuir intervalos zero ao outage"
                    if zeros else "sem intervalos zero"),
    }
    combined = {
        "meta": meta,
        "iperf_anchor": anchor,
        "iperf_zero_alignment": alignment,
        "flow_series_counts": flow_counts,
        "reps": summaries,
    }
    out = os.path.join(results_dir, "summary.json")
    if os.path.exists(out):
        print(f"SKIP (exists, not overwritten): {os.path.basename(out)}")
    else:
        with open(out, "x") as f:
            json.dump(combined, f, indent=2)
        print(f"wrote {os.path.basename(out)}")


def ensure_manual_flows() -> dict:
    """(rerun 2026-10-31) Ensure the experimenter-installed cl0<->ds0 flows
    (appId org.onosproject.rest, priority 400) are present. They are wiped
    when ONOS reconciles the switch tables after a restart — survival test
    verified 2026-10-31 — so this runs at rep start AND right after ONOS
    returns, and the actions are recorded in the rep data."""
    t = round(time.time(), 3)
    r = subprocess.run([sys.executable, "_manual_flows.py", "--ensure"],
                       capture_output=True, text=True, timeout=180)
    return {"t": t, "rc": r.returncode,
            "out": (r.stdout + r.stderr).strip()[-400:]}


def run_rep(rep: int, outage_s: int, pre_s: int = 75, post_s: int = 120) -> dict:
    print(f"\n=== Repetition {rep} ===")
    # 1. collector with default env
    restart_collector_default()
    if not wait_collector_cycles():
        raise RuntimeError("collector did not produce cycles")
    # 1b. experimenter-installed forwarding flows (idempotent)
    flows_pre = ensure_manual_flows()
    print(f"  manual flows (pre): rc={flows_pre['rc']}")
    # 2. baseline data
    print(f"  baseline accumulation: {pre_s}s")
    time.sleep(pre_s)

    ts = {}
    try:
        # 3. stop ONOS
        ts["t_stop_cmd"] = round(time.time(), 3)
        ts["t_stop_cmd_iso"] = now_iso()
        r = subprocess.run(["docker", "stop", "-t", "30", "c1"],
                           capture_output=True, text=True, timeout=120)
        ts["t_stopped"] = round(time.time(), 3)
        print(f"  ONOS stopped (rc={r.returncode}) at {ts['t_stopped']}")
        # 4. outage
        time.sleep(outage_s)
    finally:
        # 5. start ONOS (always, even on exception)
        ts["t_start_cmd"] = round(time.time(), 3)
        ts["t_start_cmd_iso"] = now_iso()
        r = subprocess.run(["docker", "start", "c1"],
                           capture_output=True, text=True, timeout=120)
        ts["t_started"] = round(time.time(), 3)
        print(f"  ONOS start issued (rc={r.returncode}) at {ts['t_started']}")

    # 6. wait for ONOS readiness + restore mode-1 app state
    scenario.wait_onos_ready()
    app_actions = restore_onos_apps()
    print(f"  app restore: {json.dumps(app_actions)[:300]}")
    # 6b. ONOS wiped the manual flows on reconcile — reinstall them so the
    # post-outage window has traffic (wipe itself is a recorded finding)
    flows_post = ensure_manual_flows()
    print(f"  manual flows (post-restore): rc={flows_post['rc']}")

    # 7. post-outage window + drain
    print(f"  post-outage window: {post_s}s (+15s drain)")
    time.sleep(post_s + 15)

    # 8. query ClickHouse — raw per-second per-series rows
    t_from = int(ts["t_stop_cmd"] - 60)
    t_to = int(ts["t_start_cmd"] + post_s)
    raw = {}
    buckets = {}
    for key, (table, metric, kind) in METRICS.items():
        rows = query_metric_raw(table, metric, t_from, t_to)
        raw[key] = rows
        per_second = derive_per_second(rows, kind)
        buckets[key] = {
            "rows": {str(k): v for k, v in
                     bucketize(per_second["rows"], ts["t_stop_cmd"]).items()},
            "new_data": {str(k): v for k, v in
                         bucketize(per_second["new_data"], ts["t_stop_cmd"]).items()},
        }
        n_rows = sum(int(r["c"]) for r in rows)
        n_new = sum(per_second["new_data"].values())
        print(f"  {key:14s}: {n_rows} rows, {n_new} new-data events "
              f"({len(rows)} second-series groups)")

    rep_data = {
        "rep": rep,
        "timestamps": ts,
        "outage_s": outage_s,
        "pre_s": pre_s,
        "post_s": post_s,
        "app_restore_actions": app_actions,
        "manual_flows": {"pre": flows_pre, "post_restore": flows_post},
        "raw_per_second_series": raw,
        "buckets_5s": buckets,
    }
    rep_data["analysis"] = analyze_rep(rep_data)
    return rep_data


def run_test(reps: int, outage_s: int, pre_s: int = 75, post_s: int = 120):
    print("=== Chart 7 Step 3: ONOS-outage resilience ===")
    print(f"  windows: pre={pre_s}s outage={outage_s}s post={post_s}s")
    branch = subprocess.run(["git", "branch", "--show-current"],
                            capture_output=True, text=True).stdout.strip()
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain"],
                           capture_output=True, text=True).stdout.strip()
    print(f"  branch: {branch}  commit: {commit}")
    print(f"  dirty:\n{dirty or '(clean)'}")

    if not wait_for_clickhouse(timeout=30):
        print("ERROR: ClickHouse not available")
        return

    os.makedirs(RESULTS_DIR, exist_ok=True)
    t_begin = time.time()
    all_reps = []
    for i in range(1, reps + 1):
        # 20 min budget guard: each rep costs ~ pre + outage + post + ~90 s
        # for ONOS readiness + collector restart
        projected = pre_s + outage_s + post_s + 90
        if time.time() - t_begin + projected > 20 * 60:
            print(f"\nBudget guard: skipping rep {i} "
                  f"(elapsed {time.time()-t_begin:.0f}s)")
            break
        rep_data = run_rep(i, outage_s, pre_s=pre_s, post_s=post_s)
        all_reps.append(rep_data)
        with open(os.path.join(RESULTS_DIR, f"rep_{i}.json"), "w") as f:
            json.dump(rep_data, f, indent=2)

    summary = {
        "branch": branch,
        "commit": commit,
        "dirty": dirty,
        "outage_s": outage_s,
        "started_iso": datetime.fromtimestamp(t_begin, timezone.utc).isoformat(),
        "elapsed_s": round(time.time() - t_begin, 1),
        "reps_completed": len(all_reps),
        "reps": all_reps,
    }
    with open(os.path.join(RESULTS_DIR, "07_outage_results.json"), "w") as f:
        json.dump(summary, f, indent=2)

    # report
    print(f"\n=== Results ({len(all_reps)} reps) ===")
    for rep_data in all_reps:
        print(f"\n--- rep {rep_data['rep']} ---")
        for key, a in rep_data["analysis"].items():
            rec = a["recovery_s_after_onos_start"]
            rec_s = f"{rec:.0f}s" if rec is not None else "não recuperou na janela"
            print(f"  {key:14s}: pre_new={a['pre_new_data_per_5s']}/5s  "
                  f"new_during_outage={a['buckets_with_new_data_during_outage']}/"
                  f"{a['outage_buckets_total']} buckets  "
                  f"rows_during={a['buckets_with_rows_during_outage']}  "
                  f"recovery={rec_s}")
    print(f"\nRaw data saved to {RESULTS_DIR}/")
    write_summaries()


# ─── Plot ────────────────────────────────────────────────────────────────────

def _save(name: str):
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    png = os.path.join(OUTPUT_DIR, f"{name}.png")
    pdf = os.path.join(OUTPUT_DIR, f"{name}.pdf")
    plt.savefig(png, dpi=300, bbox_inches="tight")
    plt.savefig(pdf, bbox_inches="tight")
    plt.close()
    print(f"Chart saved: {png}")
    print(f"Chart saved: {pdf}")


def plot_charts():
    path = os.path.join(RESULTS_DIR, "07_outage_results.json")
    if not os.path.exists(path):
        print("ERROR: no results — run --run first")
        return
    with open(path) as f:
        summary = json.load(f)
    reps = summary["reps"]
    if not reps:
        print("ERROR: no repetitions in results")
        return
    # iperf: intervalos de 1 s em tempo absoluto (ancoragem via mtime,
    # ver parse_iperf_intervals / summary.json -> iperf_anchor)
    log_path = os.path.join(RESULTS_DIR, "iperf_client.log")
    _t0_ip, iperf, _anchor = (None, [], None)
    if os.path.exists(log_path):
        _t0_ip, iperf, _anchor = parse_iperf_intervals(log_path)

    colors = {
        "latency": "#E65100", "throughput": "#1565C0",
        "port_bytes": "#2E7D32", "port_packets": "#66BB6A",
        "flow_bytes": "#7B1FA2", "flow_packets": "#E91E63",
        "onos_requests": "#455A64",
    }
    # flow_bytes (roxo, sólido) vs flow_packets (magenta, tracejado)
    styles = {"flow_packets": "--"}

    n_cols = 3 if iperf else 2
    fig, axes = plt.subplots(len(reps), n_cols, squeeze=False,
                             figsize=(4.3 * n_cols, 4.4 * len(reps)),
                             sharex=False)
    for row in range(len(reps)):
        rd = reps[row]
        t_stop = rd["timestamps"]["t_stop_cmd"]
        t_stopped = rd["timestamps"]["t_stopped"]
        t_started = rd["timestamps"]["t_started"]
        span = t_started - t_stop
        down_from = t_stopped - t_stop  # downtime efetivo, rel. ao stop cmd
        # faixa completa de buckets: -pre_s .. (outage + post_s), vazios = 0
        nb_pre = int(rd["pre_s"] // 5)
        nb_end = int((span + rd["post_s"]) // 5)
        all_buckets = list(range(-nb_pre, nb_end + 1))
        xs = [b * 5 + 2.5 for b in all_buckets]
        # buckets em que TODAS as famílias têm 0 rows (gap da grade de export
        # ou borda da janela): sombreados em cinza claro nas duas colunas
        fams = [agg for agg in rd["buckets_5s"].values() if agg["rows"]]
        zero_bs = [b for b in all_buckets if fams and
                   all(a["rows"].get(str(b), 0) == 0 for a in fams)]
        for col, metric_kind in enumerate(("rows", "new_data")):
            ax = axes[row][col]
            for key, agg in rd["buckets_5s"].items():
                if not agg[metric_kind]:
                    # série sem dado algum na janela: ausente, não desenhada como 0
                    continue
                vals = [agg[metric_kind].get(str(b), 0) for b in all_buckets]
                # painel "Linhas": marcadores por bucket para que buckets
                # com 0 rows fiquem visíveis (vão de 1 bucket no step pode
                # passar despercebido com 6 séries sobrepostas)
                is_rows = metric_kind == "rows"
                ax.step(xs, vals, where="mid",
                        label=METRIC_LABELS[key], color=colors[key],
                        linestyle=styles.get(key, "-"), linewidth=1.3,
                        marker="o" if is_rows else None,
                        markersize=2.4 if is_rows else 0)
            for zb in zero_bs:
                ax.axvspan(zb * 5, zb * 5 + 5, color="gray", alpha=0.35,
                           linewidth=0,
                           label="sem export neste bucket (grade de 5 s)")
            ax.axvspan(0, span, color="red", alpha=0.08,
                       label="janela de comando stop → start")
            ax.axvspan(down_from, span, color="red", alpha=0.16,
                       label="downtime efetivo (container parado)")
            ax.axvline(span, color="red", linestyle="--", linewidth=1,
                       label="docker start")
            kind_label = ("Linhas no ClickHouse"
                          if metric_kind == "rows"
                          else "Novos dados (séries com mudança de valor)")
            ax.set_title(f"Rep {rd['rep']} — {kind_label} por janela de 5 s",
                         fontsize=10)
            ax.set_ylabel("por janela de 5 s")
        if iperf:
            ax = axes[row][2]
            win = [(s - t_stop, mb) for s, e, mb in iperf
                   if -rd["pre_s"] <= s - t_stop <= span + rd["post_s"]]
            ax.step([w[0] for w in win], [w[1] for w in win], where="post",
                    color="#0D47A1", linewidth=1.1,
                    label="iperf3")
            ax.axvspan(0, span, color="red", alpha=0.08)
            ax.axvspan(down_from, span, color="red", alpha=0.16)
            ax.axvline(span, color="red", linestyle="--", linewidth=1)
            ax.set_ylim(-2, None)  # sem corte no topo: picos de retomada visíveis
            ax.set_title(f"Rep {rd['rep']} — vazão iperf3 "
                         "(20 Mbit/s nominal)", fontsize=10)
            ax.set_ylabel("Mbit/s")
        for ax in axes[row]:
            ax.set_xlabel("Tempo relativo ao comando docker stop (s)")
    # ── figuras por repetição (1x3, 7,5x3,2, fontes >= 10 pt) ──
    import numpy as np

    def _data_check(fig, name):
        """Por axes: nº de pontos/barras/linhas, faixa x/y dos DADOS vs
        limites; FALHA sem dados, y todo-zero indevido ou dados fora."""
        for ai, ax in enumerate(fig.axes):
            xs_all, ys_all = [], []
            npts = nbars = nlines = 0
            for ln in ax.lines:
                nlines += 1
                xs_all += list(ln.get_xdata())
                ys_all += list(ln.get_ydata())
                npts += len(ln.get_xdata())
            for c in ax.containers:
                nbars += len(c)
                for p in c.patches:
                    xx, yy = p.get_xy()
                    xs_all.append(xx)
                    ys_all.append(yy + p.get_height())
            x0d, x1d = ax.get_xlim()
            y0d, y1d = ax.get_ylim()
            msg = (f"  [dados] {name} axes{ai}: {npts} pts, {nbars} barras, "
                   f"{nlines} linhas")
            if not xs_all:
                print(msg + " — SEM DADOS")
                raise RuntimeError(f"{name} axes{ai}: sem dados")
            dx0, dx1 = min(xs_all), max(xs_all)
            dy0, dy1 = min(ys_all), max(ys_all)
            print(msg + f" | x dados [{dx0:.0f},{dx1:.0f}] lim "
                  f"[{x0d:.0f},{x1d:.0f}] | y dados [{dy0:.0f},{dy1:.0f}] "
                  f"lim [{y0d:.0f},{y1d:.0f}]")
            if dy0 == 0 and dy1 == 0:
                print(f"  FALHA {name} axes{ai}: y todo zero")
                raise RuntimeError(f"{name} axes{ai}: y constante zero")
            if dx0 < x0d - 1e-9 or dx1 > x1d + 1e-9 \
                    or dy0 < y0d - 1e-9 or dy1 > y1d + 1e-9:
                print(f"  FALHA {name} axes{ai}: dados fora dos limites")
                raise RuntimeError(f"{name} axes{ai}: dados fora dos limites")

    def _text_check(fig, name, max_print=10):
        """Sobreposição par-a-par (> 4 px²) e texto fora da figura."""
        fig.canvas.draw()
        r = fig.canvas.get_renderer()
        fw, fh = fig.canvas.get_width_height()
        items = []
        for ax in fig.axes:
            x0d, x1d = ax.get_xlim()
            y0d, y1d = ax.get_ylim()
            for a in ax.texts:
                if a.get_text():
                    items.append((a, a.get_window_extent(r)))
            for a, v in zip(ax.get_xticklabels(), ax.get_xticks()):
                if a.get_text() and x0d <= v <= x1d:
                    items.append((a, a.get_window_extent(r)))
            for a, v in zip(ax.get_yticklabels(), ax.get_yticks()):
                if a.get_text() and y0d <= v <= y1d:
                    items.append((a, a.get_window_extent(r)))
            for lbl in (ax.title, ax.xaxis.label, ax.yaxis.label):
                if lbl.get_text():
                    items.append((lbl, lbl.get_window_extent(r)))
            leg = ax.get_legend()
            if leg:
                for a in leg.get_texts():
                    items.append((a, a.get_window_extent(r)))
        for a in fig.texts:
            if a.get_text():
                items.append((a, a.get_window_extent(r)))
        bad = 0
        for a, bb in items:
            if (bb.x0 < -0.5 or bb.y0 < -0.5 or bb.x1 > fw + 0.5
                    or bb.y1 > fh + 0.5):
                print(f"FORA em {name}: '{a.get_text()[:25]}'")
                bad += 1
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                b1, b2 = items[i][1], items[j][1]
                if b1.overlaps(b2):
                    w = min(b1.x1, b2.x1) - max(b1.x0, b2.x0)
                    h = min(b1.y1, b2.y1) - max(b1.y0, b2.y0)
                    if w * h > 4:
                        print(f"SOBREPOE em {name}: "
                              f"'{items[i][0].get_text()[:20]}' x "
                              f"'{items[j][0].get_text()[:20]}'")
                        bad += 1
        if bad >= max_print:
            print(f"... ({name}: >= {max_print})")
        if bad:
            raise RuntimeError(f"{name}: {bad} problemas de texto")

    def _few_xticks(ax, k=4):
        from matplotlib.ticker import MaxNLocator
        ax.xaxis.set_major_locator(MaxNLocator(k))

    # limites compartilhados derivados da rep 1 (reps 2-3 usam os MESMOS;
    # janelas ~idênticas — declarado)
    def rep_limits():
        rd0 = reps[0]
        t_stop0 = rd0["timestamps"]["t_stop_cmd"]
        span0 = rd0["timestamps"]["t_started"] - t_stop0
        nb_pre0 = int(rd0["pre_s"] // 5)
        nb_end0 = int((span0 + rd0["post_s"]) // 5)
        ymax_rows = 0.0
        ymax_new = 0.0
        for agg in rd0["buckets_5s"].values():
            for v in agg["rows"].values():
                ymax_rows = max(ymax_rows, float(v))
            for v in agg["new_data"].values():
                ymax_new = max(ymax_new, float(v))
        ymax_ip = 0.0
        if iperf:
            for s, e, mb in iperf:
                if -rd0["pre_s"] <= s - t_stop0 <= span0 + rd0["post_s"]:
                    ymax_ip = max(ymax_ip, mb)
        return {"x0": -(nb_pre0 * 5), "x1": (nb_end0 + 1) * 5,
                "rows": ymax_rows * 1.15, "new": ymax_new * 1.15,
                "ip": ymax_ip * 1.15}

    LIM = rep_limits()

    for rd in reps:
        t_stop = rd["timestamps"]["t_stop_cmd"]
        t_stopped = rd["timestamps"]["t_stopped"]
        t_started = rd["timestamps"]["t_started"]
        span = t_started - t_stop
        down_from = t_stopped - t_stop
        nb_pre = int(rd["pre_s"] // 5)
        nb_end = int((span + rd["post_s"]) // 5)
        all_buckets = list(range(-nb_pre, nb_end + 1))
        xs = [b * 5 + 2.5 for b in all_buckets]
        fams = [agg for agg in rd["buckets_5s"].values() if agg["rows"]]
        zero_bs = [b for b in all_buckets if fams and
                   all(a["rows"].get(str(b), 0) == 0 for a in fams)]
        fig, axs = plt.subplots(1, 3, figsize=(8.0, 3.4),
                                layout="constrained")
        # (a) linhas por bucket (marcadores p/ buckets zerados visíveis)
        ax = axs[0]
        for key, agg in rd["buckets_5s"].items():
            if not agg["rows"]:
                continue
            vals = [agg["rows"].get(str(b), 0) for b in all_buckets]
            ax.step(xs, vals, where="mid", label=METRIC_LABELS[key],
                    color=colors[key], linestyle=styles.get(key, "-"),
                    linewidth=1.2, marker="o", markersize=2.2)
        for zb in zero_bs:
            ax.axvspan(zb * 5, zb * 5 + 5, color="gray", alpha=0.35,
                       linewidth=0,
                       label="sem export neste bucket" if zb == zero_bs[0]
                       else None)
        ax.axvspan(0, span, color="red", alpha=0.08, linewidth=0,
                   label="janela stop → start")
        ax.axvspan(down_from, span, color="red", alpha=0.16, linewidth=0,
                   label="downtime efetivo")
        ax.axvline(span, color="red", linestyle="--", linewidth=1,
                   label="docker start")
        ax.set_xlim(LIM["x0"], LIM["x1"])
        ax.set_ylim(0, LIM["rows"])
        ax.set_ylabel("linhas / 5 s", fontsize=10)
        _few_xticks(ax)
        ax.tick_params(labelsize=9)
        # (b) séries com mudança de valor por bucket
        ax = axs[1]
        for key, agg in rd["buckets_5s"].items():
            if not agg["new_data"]:
                continue
            vals = [agg["new_data"].get(str(b), 0) for b in all_buckets]
            ax.step(xs, vals, where="mid", color=colors[key],
                    linestyle=styles.get(key, "-"), linewidth=1.2)
        for zb in zero_bs:
            ax.axvspan(zb * 5, zb * 5 + 5, color="gray", alpha=0.35,
                       linewidth=0)
        ax.axvspan(0, span, color="red", alpha=0.08, linewidth=0)
        ax.axvspan(down_from, span, color="red", alpha=0.16, linewidth=0)
        ax.axvline(span, color="red", linestyle="--", linewidth=1)
        ax.set_xlim(LIM["x0"], LIM["x1"])
        ax.set_ylim(0, LIM["new"])
        ax.set_ylabel("mudanças / 5 s", fontsize=10)
        _few_xticks(ax)
        ax.tick_params(labelsize=9)
        # (c) iperf
        ax = axs[2]
        if iperf:
            win = [(s - t_stop, mb) for s, e, mb in iperf
                   if -rd["pre_s"] <= s - t_stop <= span + rd["post_s"]]
            ax.step([w[0] for w in win], [w[1] for w in win], where="post",
                    color="#0D47A1", linewidth=1.1,
                    label="iperf3 (Mbit/s)")
        ax.axvspan(0, span, color="red", alpha=0.08, linewidth=0)
        ax.axvspan(down_from, span, color="red", alpha=0.16, linewidth=0)
        ax.axvline(span, color="red", linestyle="--", linewidth=1)
        ax.set_xlim(LIM["x0"], LIM["x1"])
        ax.set_ylim(-2, LIM["ip"])
        ax.set_ylabel("Mbit/s", fontsize=10)
        _few_xticks(ax)
        ax.tick_params(labelsize=9)
        for axx in axs:
            axx.set_xlabel("tempo rel. ao stop (s)", fontsize=9)
        for letra, axx in zip("abc", axs):
            axx.text(0.0, 1.05, f"({letra})", transform=axx.transAxes,
                     fontsize=10, va="bottom", ha="left")
        by_label = {}
        for axx in axs:
            for h, l in zip(*axx.get_legend_handles_labels()):
                by_label.setdefault(l, h)
        # legenda em grade 3x4 (12 entradas curtas) dentro da largura
        fig.legend(by_label.values(), by_label.keys(),
                   loc="outside lower center", ncols=4, fontsize=9,
                   frameon=False)
        base = os.path.join(OUTPUT_DIR,
                            f"07c_onos_outage_resilience_rep{rd['rep']}")
        for ext in ("png", "pdf"):
            fig.savefig(f"{base}.{ext}", dpi=300)
            print(f"Panel saved: {base}.{ext}")
        _data_check(fig, f"07c_rep{rd['rep']}")
        _text_check(fig, f"07c_rep{rd['rep']}")
        plt.close(fig)

    # legenda única fora da área dos dados (dedup por rótulo), abaixo dos
    # painéis — sem nota de rodapé (o conteúdo da nota virou a subseção
    # "Como ler o gráfico 07c" do 07_analysis.md).
    # ATENÇÃO: o loop por-rep acima rebinda `fig`; recuperar a combinada
    # via `axes` (bug real: a combinada estava sendo salva com o conteúdo
    # da rep 3 e rep 3 recebia uma segunda legenda)
    cfig = axes[0][0].figure
    by_label = {}
    for row_axes in axes:
        for ax in list(row_axes):
            for h, l in zip(*ax.get_legend_handles_labels()):
                by_label.setdefault(l, h)
    cfig.legend(by_label.values(), by_label.keys(), loc="lower center",
                bbox_to_anchor=(0.5, 0.02), ncol=3, fontsize=7.5,
                frameon=False)
    cfig.tight_layout(rect=[0, 0.07, 1, 1])
    plt.figure(cfig.number)
    _save("07c_onos_outage_resilience")


# ─── CLI ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--run" in sys.argv:
        def arg(name, default=None):
            if name in sys.argv:
                return sys.argv[sys.argv.index(name) + 1]
            return default
        reps = int(arg("--reps", "3"))
        outage = int(arg("--outage", "90"))
        pre = int(arg("--pre", "75"))
        post = int(arg("--post", "120"))
        run_test(reps, outage, pre_s=pre, post_s=post)
    elif "--summarize" in sys.argv:
        write_summaries()
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage:")
        print("  python 07_onos_outage.py --run [--reps 3] [--outage 90] [--pre 75] [--post 120]")
        print("  python 07_onos_outage.py --summarize   # summary.json from rep_N.json on disk (no rerun)")
        print("  python 07_onos_outage.py --plot")
