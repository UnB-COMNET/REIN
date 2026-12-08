"""
Chart 02: Data Loss During ClickHouse Outage (Per-Series Gap Detection)

For each series (MetricName + Attributes), detects:
  1. GAPS: intervals between consecutive timestamps > 1.5× sample interval
  2. DUPLICATES: count() vs count(DISTINCT stable_key)

Protocol per branch:
  - 3× outage 30s + 2× outage 120s + 1 no-outage control + 1 positive control
  - Full drain wait (Kafka consumer lag = 0) before measuring
  - Positive control: stop collector 20s → detector must report gaps > 0
  - Identical queries on every branch
  - Raw timestamps saved per series for reproducibility

Usage:
  python 02_data_loss_outage.py --run
  python 02_data_loss_outage.py --plot
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from statistics import median

from _utils import (
    ch_query, ch_query_scalar, docker_cmd, wait_for_clickhouse,
    setup_matplotlib, save_chart, OUTPUT_DIR,
)

plt = setup_matplotlib()

RESULTS_DIR = os.path.join(OUTPUT_DIR, "results")
RESULTS_FILE = os.path.join(RESULTS_DIR, "02_data_loss.json")
GAP_THRESHOLD = 1.5
STABLE_POLL_INTERVAL = 5
DOCKER_STOP_TIMEOUT = 30  # grace period to avoid SIGKILL data loss


# ─── Metadata ───────────────────────────────────────────────────────────────

def collect_metadata() -> dict:
    """Collect git commit, dirty flag, branch, versions, env vars."""
    branch = subprocess.run(["git", "branch", "--show-current"],
                            capture_output=True, text=True).stdout.strip()
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                            capture_output=True, text=True).stdout.strip()
    dirty = subprocess.run(["git", "status", "--porcelain"],
                           capture_output=True, text=True).stdout.strip() != ""

    versions = {}
    try:
        versions["clickhouse"] = str(ch_query_scalar("SELECT version()") or "")
    except Exception:
        pass
    try:
        r = subprocess.run(["docker", "exec", "kafka", "/opt/kafka/bin/kafka-topics.sh",
                            "--bootstrap-server", "localhost:9092", "--version"],
                           capture_output=True, text=True, timeout=10)
        versions["kafka"] = r.stdout.strip() or r.stderr.strip()
    except Exception:
        pass
    try:
        import requests
        r = requests.get("http://localhost:8181/onos/v1/system", auth=("onos", "rocks"), timeout=5)
        versions["onos"] = r.json().get("version", "")
    except Exception:
        pass

    env_vars = {
        "CLICKHOUSE_URL": os.environ.get("CLICKHOUSE_URL", "http://localhost:8123"),
        "CLICKHOUSE_DB": os.environ.get("CLICKHOUSE_DB", "otel"),
    }

    return {"branch": branch, "commit": commit, "dirty": dirty,
            "versions": versions, "env": env_vars,
            "timestamp": datetime.now(timezone.utc).isoformat()}


# ─── Kafka consumer lag ─────────────────────────────────────────────────────

def kafka_consumer_lag() -> int:
    try:
        r = subprocess.run(
            ["docker", "exec", "kafka",
             "/opt/kafka/bin/kafka-consumer-groups.sh",
             "--bootstrap-server", "localhost:9092",
             "--describe", "--all-groups"],
            capture_output=True, text=True, timeout=15)
        total = 0
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 6:
                try:
                    lag = int(parts[5])
                    if lag > 0:
                        total += lag
                except ValueError:
                    pass
        return total
    except Exception:
        return -1


def wait_for_full_drain(timeout: int = 120) -> dict:
    """Wait until Kafka consumer lag = 0."""
    print("  Drain (lag=0)...", end=" ", flush=True)
    start = time.time()
    lag = -1
    while time.time() - start < timeout:
        lag = kafka_consumer_lag()
        if lag == 0:
            elapsed = time.time() - start
            print(f"OK ({elapsed:.1f}s)")
            return {"lag": 0, "elapsed_s": round(elapsed, 1)}
        time.sleep(STABLE_POLL_INTERVAL)
    elapsed = time.time() - start
    print(f"TIMEOUT ({elapsed:.1f}s, lag={lag})")
    return {"lag": lag, "elapsed_s": round(elapsed, 1), "timeout": True}


# ─── Timestamp parsing ──────────────────────────────────────────────────────

def _parse_ts(s: str) -> float:
    try:
        return datetime.fromisoformat(s.replace(" ", "T")).timestamp()
    except Exception:
        return 0.0


# ─── Per-series gap detection (Item 2 fix: filter by Attributes) ────────────

def get_series_timestamps(table: str, since_ts: float, until_ts: float) -> dict[str, list[float]]:
    """Get timestamps grouped by series (MetricName + Attributes).

    Returns {series_key: [sorted timestamps]}.
    """
    rows = ch_query(
        f"SELECT MetricName, Attributes, TimeUnix FROM {table} "
        f"WHERE TimeUnix >= {since_ts:.3f} AND TimeUnix <= {until_ts:.3f} "
        f"ORDER BY MetricName, Attributes, TimeUnix"
    )
    series = {}
    for r in rows:
        key = f"{r['MetricName']}|{json.dumps(r.get('Attributes', {}), sort_keys=True)}"
        series.setdefault(key, []).append(_parse_ts(r["TimeUnix"]))
    return series


def estimate_sample_interval(timestamps: list[float]) -> float:
    if len(timestamps) < 2:
        return 0.0
    intervals = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    intervals = [i for i in intervals if i > 0]
    return median(intervals) if intervals else 0.0


def count_gaps(timestamps: list[float], sample_interval: float) -> dict:
    if len(timestamps) < 2 or sample_interval <= 0:
        return {"gaps": 0, "max_interval": 0.0, "expected_interval": sample_interval}
    intervals = [timestamps[i + 1] - timestamps[i] for i in range(len(timestamps) - 1)]
    threshold = GAP_THRESHOLD * sample_interval
    gaps = sum(1 for i in intervals if i > threshold)
    return {"gaps": gaps, "max_interval": round(max(intervals), 3),
            "expected_interval": round(sample_interval, 3),
            "gap_threshold": round(threshold, 3)}


def detect_series_gaps(table: str, outage_start: float, outage_end: float,
                       pre_window: float = 60.0) -> list[dict]:
    """For each series: estimate sample interval from pre-outage, count gaps in window."""
    now = time.time()
    # Cap window_end to now (Item 2: don't query future)
    win_end = min(outage_end + 5.0, now)
    win_start = outage_start - 5.0

    # Get pre-outage timestamps (same series) for sample interval estimation
    pre_series = get_series_timestamps(table, outage_start - pre_window, outage_start)
    # Get outage-window timestamps
    win_series = get_series_timestamps(table, win_start, win_end)

    all_keys = set(pre_series.keys()) | set(win_series.keys())
    print(f"  {table}: {len(all_keys)} series")

    results = []
    for key in sorted(all_keys):
        pre_ts = pre_series.get(key, [])
        win_ts = win_series.get(key, [])
        si = estimate_sample_interval(pre_ts)
        gi = count_gaps(win_ts, si)
        results.append({"series": key, "count": len(win_ts), **gi,
                        "raw_timestamps": [round(t, 3) for t in win_ts]})
    return results


# ─── Duplicate detection ────────────────────────────────────────────────────

def detect_duplicates(table: str, since_ts: float, until_ts: float) -> dict:
    total = int(float(ch_query_scalar(
        f"SELECT count() FROM {table} "
        f"WHERE TimeUnix >= {since_ts:.3f} AND TimeUnix <= {until_ts:.3f}") or 0))
    distinct = int(float(ch_query_scalar(
        f"SELECT count() FROM ("
        f" SELECT TimeUnix, MetricName, Attributes FROM {table}"
        f" WHERE TimeUnix >= {since_ts:.3f} AND TimeUnix <= {until_ts:.3f}"
        f" GROUP BY TimeUnix, MetricName, Attributes)") or 0))
    return {"total_rows": total, "distinct_keys": distinct, "duplicate_rows": total - distinct}


# ─── Kafka offsets ──────────────────────────────────────────────────────────

def _get_kafka_offsets() -> int:
    total = 0
    for topic in ["otel-metrics-gauge", "otel-metrics-sum"]:
        try:
            r = subprocess.run(
                ["docker", "exec", "kafka",
                 "/opt/kafka/bin/kafka-get-offsets.sh",
                 "--bootstrap-server", "localhost:9092",
                 "--topic", topic, "--time", "-1"],
                capture_output=True, text=True, timeout=15)
            if r.stdout.strip():
                total += int(r.stdout.strip().split(":")[-1])
        except Exception:
            pass
    return total


# ─── Measurement helpers ────────────────────────────────────────────────────

def _measure(outage_start: float, outage_end: float) -> dict:
    """Run gap + duplicate detection on both tables."""
    gauge_gaps = detect_series_gaps("otel_metrics_gauge", outage_start, outage_end)
    sum_gaps = detect_series_gaps("otel_metrics_sum", outage_start, outage_end)
    gauge_dups = detect_duplicates("otel_metrics_gauge", outage_start, outage_end)
    sum_dups = detect_duplicates("otel_metrics_sum", outage_start, outage_end)
    total_gaps = sum(s["gaps"] for s in gauge_gaps) + sum(s["gaps"] for s in sum_gaps)
    total_dups = gauge_dups["duplicate_rows"] + sum_dups["duplicate_rows"]
    return {"gauge_series": gauge_gaps, "sum_series": sum_gaps,
            "gauge_duplicates": gauge_dups, "sum_duplicates": sum_dups,
            "total_gaps": total_gaps, "total_duplicates": total_dups}


def _safe_stop_clickhouse():
    """Stop ClickHouse with 30s grace period (Item 1 fix: avoid SIGKILL data loss)."""
    subprocess.run(["docker", "stop", "-t", str(DOCKER_STOP_TIMEOUT), "clickhouse"],
                   capture_output=True, text=True, timeout=DOCKER_STOP_TIMEOUT + 10)


# ─── Outage repetition ──────────────────────────────────────────────────────

def run_outage_rep(outage_duration: int, drain_timeout: int, rep_id: int) -> dict:
    print(f"\n--- Rep {rep_id} (outage={outage_duration}s) ---")
    ch_before = int(float(ch_query_scalar("SELECT count() FROM otel_metrics_gauge") or 0))

    # Record outage start right after docker stop returns (Item 5)
    _safe_stop_clickhouse()
    outage_start = time.time()
    print(f"  CH stopped at {outage_start:.3f}, waiting {outage_duration}s...")
    time.sleep(outage_duration)

    docker_cmd("start", "clickhouse")
    restart_ts = time.time()
    if not wait_for_clickhouse(timeout=60):
        return {"error": "CH did not recover", "rep_id": rep_id, "outage_duration_s": outage_duration}

    drain = wait_for_full_drain(timeout=drain_timeout)
    outage_end = time.time()

    ch_after = int(float(ch_query_scalar("SELECT count() FROM otel_metrics_gauge") or 0))
    print(f"  Gaps/duplicates detection...")
    m = _measure(outage_start, outage_end)
    print(f"  Gaps: {m['total_gaps']}, Dups: {m['total_duplicates']}, "
          f"CH: {ch_before}→{ch_after}, drain: {drain['elapsed_s']}s")

    return {"rep_id": rep_id, "outage_duration_s": outage_duration,
            "outage_start": outage_start, "restart_ts": restart_ts, "outage_end": outage_end,
            "ch_before": ch_before, "ch_after": ch_after, "drain": drain, **m}


# ─── No-outage control ──────────────────────────────────────────────────────

def run_control(rep_id: int = 0, sample_s: int = 60) -> dict:
    print(f"\n--- Control (no outage, {sample_s}s) ---")
    window_start = time.time()
    time.sleep(sample_s)
    window_end = time.time()
    print("  Gaps/duplicates detection (baseline)...")
    m = _measure(window_start, window_end)
    print(f"  Baseline gaps: {m['total_gaps']}, dups: {m['total_duplicates']}")
    return {"rep_id": rep_id, "window_start": window_start, "window_end": window_end,
            "window_duration_s": sample_s, **m}


# ─── Positive control (Item 3: stop collector 20s, must detect gaps) ────────

def run_positive_control(rep_id: int = 0) -> dict:
    print(f"\n--- Positive control (stop collector 20s) ---")
    gap_start = time.time()
    try:
        subprocess.run(["docker", "stop", "-t", "10", "collector"],
                       capture_output=True, text=True, timeout=20)
        print("  Collector stopped, waiting 20s...")
        time.sleep(20)
    finally:
        subprocess.run(["docker", "start", "collector"],
                       capture_output=True, text=True, timeout=30)
        time.sleep(5)  # let it reconnect

    gap_end = time.time()
    print("  Gaps/duplicates detection...")
    m = _measure(gap_start, gap_end)
    detected = m["total_gaps"] > 0
    print(f"  Gaps: {m['total_gaps']} → {'DETECTED' if detected else 'NOT DETECTED (detector broken!)'}")
    return {"rep_id": rep_id, "gap_start": gap_start, "gap_end": gap_end,
            "gaps_detected": detected, **m}


# ─── Run phase ──────────────────────────────────────────────────────────────

def run_test():
    """Run: 3×30s + 2×120s + control + positive control."""
    meta = collect_metadata()
    branch = meta["branch"]
    print(f"=== Chart 02: Per-Series Gap Detection ===")
    print(f"  Branch: {branch}  Commit: {meta['commit']}  Dirty: {meta['dirty']}")
    print(f"  Plan: 3×30s + 2×120s + control + positive control")
    print(f"  Gap threshold: {GAP_THRESHOLD}x sample interval")

    if not wait_for_clickhouse(timeout=30):
        print("ERROR: ClickHouse not available")
        return

    reps_30s = []
    for i in range(1, 4):
        reps_30s.append(run_outage_rep(30, 120, i))

    reps_120s = []
    for i in range(1, 3):
        reps_120s.append(run_outage_rep(120, 180, i))

    control = run_control(sample_s=60)
    positive = run_positive_control()

    # Check positive control
    if not positive["gaps_detected"]:
        print("\n  WARNING: Positive control did NOT detect gaps. Detector may be broken.")

    result = {
        **meta,
        "gap_threshold": GAP_THRESHOLD,
        "reps_30s": reps_30s,
        "reps_120s": reps_120s,
        "control": control,
        "positive_control": positive,
        "summary": {
            "gaps_30s": [r.get("total_gaps", 0) for r in reps_30s if "error" not in r],
            "gaps_120s": [r.get("total_gaps", 0) for r in reps_120s if "error" not in r],
            "control_gaps": control["total_gaps"],
            "positive_control_gaps": positive["total_gaps"],
            "positive_control_detected": positive["gaps_detected"],
            "dups_30s": [r.get("total_duplicates", 0) for r in reps_30s if "error" not in r],
            "dups_120s": [r.get("total_duplicates", 0) for r in reps_120s if "error" not in r],
            "control_dups": control["total_duplicates"],
        },
    }

    print(f"\n=== Summary for {branch} ===")
    s = result["summary"]
    print(f"  30s gaps:  {s['gaps_30s']}")
    print(f"  120s gaps: {s['gaps_120s']}")
    print(f"  Control:   {s['control_gaps']}")
    print(f"  Positive:  {s['positive_control_gaps']} ({'OK' if s['positive_control_detected'] else 'BROKEN'})")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    all_results = {}
    if os.path.exists(RESULTS_FILE):
        with open(RESULTS_FILE) as f:
            all_results = json.load(f)
    all_results[branch] = result
    with open(RESULTS_FILE, "w") as f:
        json.dump(all_results, f, indent=2)
    print(f"\nResults saved to {RESULTS_FILE}")


# ─── Plot phase ─────────────────────────────────────────────────────────────

def _find_series(rep, target="172.17.0.4"):
    """Find a gauge latency series with dst_device matching target."""
    for s in rep.get("gauge_series", []):
        if target in s.get("series", ""):
            return s
    return rep.get("gauge_series", [{}])[0] if rep.get("gauge_series") else {}


def plot_chart():
    """3-row timeline figure from saved JSON."""
    if not os.path.exists(RESULTS_FILE):
        print("ERROR: No results found. Run --run on both branches first.")
        return
    with open(RESULTS_FILE) as f:
        all_results = json.load(f)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    branch_a = "feat/kafka-otlp-bridge"
    branch_b = "feat/collector-module"
    # cores consistentes com o piloto: Kafka bridge laranja, Kafka direct azul
    colors = {branch_a: "#E65100", branch_b: "#1565C0"}
    labels = {branch_a: "Kafka bridge", branch_b: "Kafka direct"}

    def _fig_text_overlaps(fig, name, max_print=15):
        """Verificação FORTE de texto: pares sobrepostos (> 4 px²) E artistas
        fora da área da figura (clipped). Inclui títulos, rótulos de eixo,
        ticks (apenas os EM VISTA), legendas e fig.text. FALHA se houver."""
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
                print(f"FORA em {name}: '{a.get_text()[:25]}' "
                      f"bbox=({bb.x0:.0f},{bb.y0:.0f},{bb.x1:.0f},"
                      f"{bb.y1:.0f}) fig=({fw},{fh})")
                bad += 1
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
                        bad += 1
        if bad >= max_print:
            print(f"... ({name}: >= {max_print} problemas)")
        if bad:
            raise RuntimeError(f"{name}: {bad} problemas de texto")

    def _check_artists(fig, name):
        """Falha se algum axes não tem artistas plotados; imprime contagens."""
        for ax in fig.axes:
            n = len(ax.lines) + len(ax.containers) + len(ax.patches) \
                + len(ax.collections)
            print(f"  [artistas] {name}: {n} plotados, {len(ax.texts)} textos")
            if n == 0:
                raise RuntimeError(f"{name}: axes sem artistas plotados")

    # 4 painéis em UMA figura, 6,3 in de largura (formato de figura)
    fig = plt.figure(figsize=(6.3, 6.5), constrained_layout=True)
    # reserva a faixa inferior para o rodapé (fig.text não é contabilizado
    # pelo constrained_layout; sem isso ele toca os rótulos do eixo x)
    fig.get_layout_engine().set(rect=(0, 0.045, 1, 0.955))
    from matplotlib.ticker import MaxNLocator
    gs = fig.add_gridspec(3, 2, wspace=0.30)
    ax1 = fig.add_subplot(gs[0, :])
    ax2 = fig.add_subplot(gs[1, :])
    ax3 = fig.add_subplot(gs[2, 0])
    ax4 = fig.add_subplot(gs[2, 1])

    # --- Linhas 1-2: interrupção de 120 s (rep 1), série representativa ---
    for ax, branch in [(ax1, branch_a), (ax2, branch_b)]:
        r = all_results[branch]
        rep = r["reps_120s"][0]
        series = _find_series(rep)
        ts = series.get("raw_timestamps", [])
        outage_start = rep["outage_start"]
        restart_ts = rep.get("restart_ts", outage_start)
        gaps = rep.get("total_gaps", 0)
        x = [t - outage_start for t in ts]
        outage_dur = restart_ts - outage_start
        ax.axvspan(0, outage_dur, alpha=0.2, color="red",
                   label="indisponibilidade")
        ax.plot(x, [0] * len(x), "|", color=colors[branch], markersize=10,
                label="amostras")
        ax.set_xlim(min(x + [0]) - 5, max(x + [outage_dur]) + 5)
        ax.set_ylim(-1, 1)
        ax.set_yticks([])
        status = "sem lacunas" if gaps == 0 else f"{gaps} lacunas"
        ax.set_title(f"{labels[branch]} — interrupção 120 s (rep 1): "
                     f"{status}", fontsize=9)
        ax.legend(fontsize=9, loc="upper right")
        ax.tick_params(labelsize=9)

    ax1.set_xlabel("Tempo relativo ao início da indisponibilidade (s)",
                   fontsize=9)
    ax2.set_xlabel("Tempo relativo ao início da indisponibilidade (s)",
                   fontsize=9)

    # --- Linha 3: controle positivo (as duas arquiteturas) ---
    for ax, branch in [(ax3, branch_a), (ax4, branch_b)]:
        pc = all_results[branch]["positive_control"]
        series = _find_series(pc)
        ts = series.get("raw_timestamps", [])
        gap_start = pc["gap_start"]
        gap_end = pc["gap_end"]
        gaps = pc.get("total_gaps", 0)
        max_interval = series.get("max_interval", 0)
        x = [t - gap_start for t in ts]
        gap_dur = gap_end - gap_start
        ax.axvspan(0, gap_dur, alpha=0.2, color="red",
                   label="coletor parado (comando)")
        ax.plot(x, [0] * len(x), "|", color=colors[branch], markersize=8,
                label="amostras")
        ax.set_xlim(min(x + [0]) - 3, max(x + [gap_dur]) + 3)
        ax.set_ylim(-1, 1)
        ax.set_yticks([])
        if gaps > 0:
            status = (f"lacuna detectada (maior intervalo "
                      f"{max_interval:.0f} s)")
        else:
            status = "sem lacunas"
        ax.xaxis.set_major_locator(MaxNLocator(4))
        if gaps > 0:
            titulo = (f"{labels[branch]}:\ncontrole positivo "
                      f"(lacuna de {max_interval:.0f} s)")
        else:
            titulo = f"{labels[branch]}:\ncontrole positivo (sem lacunas)"
        ax.set_title(titulo, fontsize=9)
        ax.legend(fontsize=9, loc="upper right")
        ax.tick_params(labelsize=9)

    ax3.set_xlabel("Tempo relativo ao início da parada (s)", fontsize=9)
    ax4.set_xlabel("Tempo relativo ao início da parada (s)", fontsize=9)

    # Subtítulo com a série representativa (texto fixo, sem chaves/aspas)
    fig.text(0.5, 0.012,
             "Série representativa: latência RTT, of:...01 → 172.17.0.4",
             ha="center", fontsize=9)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    png_path = os.path.join(OUTPUT_DIR, "02_data_loss_outage.png")
    pdf_path = os.path.join(OUTPUT_DIR, "02_data_loss_outage.pdf")
    fig.savefig(png_path, dpi=300)
    fig.savefig(pdf_path)
    print(f"Chart saved: {png_path} (300 dpi) + {pdf_path}")
    _check_artists(fig, "02")
    _fig_text_overlaps(fig, "02")
    plt.close()


# ─── CLI ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--run" in sys.argv:
        run_test()
    elif "--plot" in sys.argv:
        plot_chart()
    else:
        print("Usage:")
        print("  python 02_data_loss_outage.py --run    # 3×30s + 2×120s + control + positive")
        print("  python 02_data_loss_outage.py --plot   # Generate chart")
