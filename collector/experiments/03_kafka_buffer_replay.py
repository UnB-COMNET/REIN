"""
Chart 3: Kafka Buffer Replay After Outage (arquitetura Kafka direct)

DESIGN (aprovado 2026-10-31, rodada 10; condições incorporadas):
  - Arquitetura: **Kafka direct** na árvore `experiments` (sem trocar de
    branch). A via de ingestão é idêntica à do `feat/collector-module`
    @ 437b630 exceto pelas correções de DDL (TTL/toStartOfFiveMinutes,
    commits 07c3aba/ba86b28) — verificado por `git diff 437b630 HEAD`.
  - Pré-requisito: teardown + `scenario.py up` COM SUDO (topologia íntegra;
    bring-up FORA do orçamento de 20 min, como no chart 07).
  - N=2 reps dentro do teto de 20 min. Por rep: baseline 120 s ->
    `docker stop clickhouse` (outage 240 s) -> `docker start clickhouse` ->
    recuperação ATÉ DRENAR (teto de espera: 180 s).
  - Buckets de 5 s na janela inteira; buckets de 1 s de 30 s antes a 120 s
    depois do `docker start`.
  - Séries: (1) rows por tempo de evento (TimeUnix); (2) rows por tempo de
    ingestão — PROXY `system.part_log` (event_type='NewPart', SUM(rows) por
    event_time; granularidade = bloco de insert); (3) lag dos consumer
    groups `clickhouse-gauge` e `clickhouse-sum` amostrado o mais rápido
    que a ferramenta permitir, com timestamp de cada amostra.
  - Critério de time-to-drain (declarado; ajustado com evidência ao vivo):
    lag <= 100 nos DOIS grupos em 2 amostras consecutivas e >= 30 s desde o
    docker start — o lag em regime oscila 0-90 (mensagens em voo; medido),
    logo "lag == 0" exato é insatisfatível. Métrica complementar: taxa de
    ingestão (30 s móveis) dentro de 10% da taxa de baseline.
  - Métricas por rep: taxa de baseline, pico de catch-up, rows
    reprocessadas, time-to-drain, lag máximo, timestamps do outage pelos
    comandos docker, commit, dirty + classificação.
  - ClickHouse é religado em bloco `finally`. Buckets de borda parciais
    (cruzando stop/start) são marcados na análise.
  - Lembrete: rows != dados frescos para somas cumulativas — a evidência
    aqui é o vão/burst na INGESTÃO vs ausência de vão no TEMPO DE EVENTO,
    mais a curva de lag.
  - Comparação com Kafka bridge: NÃO medida no chart 03.

Run:  python charts/03_kafka_buffer_replay.py --run [--reps 2]
Plot: python charts/03_kafka_buffer_replay.py --plot
Output: charts/output/03_kafka_buffer_replay.png (+pdf, 300 dpi) e
        charts/output/results/03_kafka_replay/{rep_N.json,summary.json}
"""
import json
import os
import subprocess
import sys
import threading
import time

from _utils import (CH_URL, OUTPUT_DIR, ch_query, docker_cmd,
                    setup_matplotlib, wait_for_clickhouse)

plt = setup_matplotlib()

RESULTS_DIR = os.path.join(OUTPUT_DIR, "results", "03_kafka_replay")
BASELINE_S = 120          # >= 2 min
OUTAGE_S = 240            # 4 min
RECOVERY_CAP_S = 180      # teto da espera de drenagem
BUCKET_S = 5
FINE_BEFORE_S = 30        # janela de 1 s: 30 s antes do docker start
FINE_AFTER_S = 120        # ... a 120 s depois
DRAIN_RATE_TOL = 0.10     # taxa dentro de 10% da baseline (métrica complementar)
DRAIN_RATE_WINDOW_S = 30  # janela móvel (>= 5 blocos de insert ~6 s)
LAG_REGIME_MAX = 100      # nível de regime medido: lag oscila 0-90 em fluxo contínuo
RUN_BUDGET_S = 20 * 60    # teto dos --run (bring-up fora)
GROUPS = {"clickhouse-gauge": "otel_metrics_gauge",
          "clickhouse-sum": "otel_metrics_sum"}
KAFKA_CG = ["/opt/kafka/bin/kafka-consumer-groups.sh",
            "--bootstrap-server", "localhost:9092", "--describe", "--group"]


# ─── lag dos consumer groups ────────────────────────────────────────────────

def sample_lag(group: str):
    """Soma da coluna LAG de todas as partições do grupo (None se indisponível)."""
    try:
        r = subprocess.run(["docker", "exec", "kafka", *KAFKA_CG, group],
                           capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    header = None
    total = 0
    found = False
    for line in r.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        if "LAG" in parts:
            header = parts
            continue
        if header and len(parts) >= len(header):
            try:
                total += int(parts[header.index("LAG")])
                found = True
            except (ValueError, IndexError):
                pass
    return total if found else None


class LagSampler(threading.Thread):
    """Amostra o lag dos dois grupos o mais rápido que a ferramenta permite."""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples = []  # (t_epoch, lag_gauge, lag_sum)
        self._halt = threading.Event()  # NÃO sombrear Thread._stop

    def run(self):
        while not self._halt.is_set():
            t = time.time()
            g = sample_lag("clickhouse-gauge")
            s = sample_lag("clickhouse-sum")
            self.samples.append((round(t, 3), g, s))

    def stop(self):
        self._halt.set()
        self.join(timeout=60)

    def latest(self):
        return self.samples[-1] if self.samples else (None, None, None)


# ─── consultas ClickHouse ───────────────────────────────────────────────────

def event_rows_per_s(table: str, t_from: float, t_to: float) -> dict:
    """Rows por segundo por tempo de EVENTO (TimeUnix)."""
    rows = ch_query(
        f"SELECT toUnixTimestamp(TimeUnix) AS t, count() AS c "
        f"FROM {table} "
        f"WHERE TimeUnix >= toDateTime64({int(t_from)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t_to)}, 9) "
        f"GROUP BY t ORDER BY t")
    return {int(r["t"]): int(r["c"]) for r in rows}


def ingest_rows_per_s(table: str | None, t_from: float, t_to: float) -> dict:
    """Rows por segundo por tempo de INGESTÃO (proxy system.part_log,
    NewPart; granularidade = bloco de insert). table=None soma as duas."""
    tbl = f" AND table = '{table}'" if table else \
        " AND table IN ('otel_metrics_gauge','otel_metrics_sum')"
    rows = ch_query(
        f"SELECT toUnixTimestamp(event_time) AS t, sum(rows) AS c "
        f"FROM system.part_log "
        f"WHERE database = 'otel' AND event_type = 'NewPart'"
        f"{tbl} "
        f"AND event_time >= toDateTime({int(t_from)}) "
        f"AND event_time < toDateTime({int(t_to)}) "
        f"GROUP BY t ORDER BY t")
    return {int(r["t"]): int(r["c"]) for r in rows}


def count_event_rows(table: str, t_from: float, t_to: float) -> int:
    return int(ch_query(
        f"SELECT count() AS c FROM {table} "
        f"WHERE TimeUnix >= toDateTime64({int(t_from)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t_to)}, 9)")[0]["c"])


def bucketize(per_s: dict, t_ref: float, bucket_s: int, t_from: float,
              t_to: float) -> dict:
    out = {}
    for t, c in per_s.items():
        b = int((t - t_ref) // bucket_s)
        out[b] = out.get(b, 0) + c
    return out


# ─── proveniência ───────────────────────────────────────────────────────────

def git_info() -> dict:
    def g(*args):
        return subprocess.run(["git", *args], capture_output=True,
                              text=True, check=True).stdout.strip()
    dirty = [l for l in g("status", "--porcelain").splitlines() if l.strip()]
    app = [l for l in dirty
           if not l.split()[-1].startswith(("collector/experiments/",
                                            ".gitignore"))]
    return {
        "commit": g("rev-parse", "--short", "HEAD"),
        "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty_files": len(dirty),
        "dirty_application_files": len(app),
        "dirty_classification": (
            "nenhum arquivo de aplicação (todos sob experiments/ ou docs da raiz)"
            if not app else f"{len(app)} arquivos de aplicação: {app[:5]}"),
    }


# ─── execução de uma rep ────────────────────────────────────────────────────

def run_rep(rep: int, sampler: LagSampler) -> dict:
    print(f"=== Rep {rep}: baseline {BASELINE_S}s ===", flush=True)
    if not wait_for_clickhouse(timeout=60):
        raise RuntimeError("ClickHouse não respondeu antes do baseline")
    t0 = time.time()
    time.sleep(BASELINE_S)
    t_stop_cmd = time.time()
    print(f"  docker stop clickhouse (outage {OUTAGE_S}s)...", flush=True)
    r = docker_cmd("stop", "clickhouse")
    t_stopped = time.time()
    print(f"  parado (rc={r.returncode}) em {t_stopped - t_stop_cmd:.1f}s",
          flush=True)
    try:
        time.sleep(OUTAGE_S)
    finally:
        t_start_cmd = time.time()
        print("  docker start clickhouse...", flush=True)
        r = docker_cmd("start", "clickhouse")
        t_started = time.time()
        print(f"  iniciado (rc={r.returncode}) em {t_started - t_start_cmd:.1f}s",
              flush=True)
        docker_cmd("start", "clickhouse")  # salvaguarda idempotente
        if not wait_for_clickhouse(timeout=120):
            raise RuntimeError("ClickHouse não voltou após o restart")

    # taxa de baseline (ingestão, janela de 60 s anterior ao stop)
    base_ing = ingest_rows_per_s(None, t_stop_cmd - 60, t_stop_cmd)
    baseline_ingest_rate = sum(base_ing.values()) / 60.0
    base_evt = {}
    for tbl in GROUPS.values():
        base_evt.update({t: base_evt.get(t, 0) + c for t, c in
                         event_rows_per_s(tbl, t0, t_stop_cmd).items()})
    baseline_event_rate = sum(base_evt.values()) / (t_stop_cmd - t0)

    # recuperação: até drenar (critério declarado) ou teto. O critério literal
    # "lag == 0" mostrou-se insatisfatível em regime (lag oscila 0-90 por
    # mensagens em voo — medido ao vivo); drenagem = lag em nível de regime
    # nos dois grupos em 2 amostras consecutivas, com >= 30 s desde o start.
    print(f"  aguardando drenagem (teto {RECOVERY_CAP_S}s; baseline "
          f"{baseline_ingest_rate:.1f} rows/s)...", flush=True)
    drained, t_drained = False, None
    regime_streak = 0
    deadline = time.time() + RECOVERY_CAP_S
    while time.time() < deadline:
        _, lg, ls = sampler.latest()
        in_regime = (lg is not None and ls is not None
                     and lg <= LAG_REGIME_MAX and ls <= LAG_REGIME_MAX)
        regime_streak = regime_streak + 1 if in_regime else 0
        if regime_streak >= 2 and time.time() - t_started >= 30:
            drained, t_drained = True, time.time()
            break
        time.sleep(5)
    # métrica complementar: taxa de ingestão pós-drenagem vs baseline
    now = time.time()
    post_rate = sum(ingest_rows_per_s(None, now - DRAIN_RATE_WINDOW_S,
                                      now).values()) / DRAIN_RATE_WINDOW_S \
        if drained else None
    t_end = time.time()
    print(f"  drenado={drained}" + (f" em {t_drained - t_started:.1f}s"
                                    if drained else " (atingiu o teto)"),
          flush=True)

    # coleta de dados brutos
    evt = {g: event_rows_per_s(tbl, t0, t_end)
           for g, tbl in GROUPS.items()}
    ing = {g: ingest_rows_per_s(tbl, t0, t_end)
           for g, tbl in GROUPS.items()}
    replayed = {g: count_event_rows(tbl, t_stop_cmd, t_start_cmd)
                for g, tbl in GROUPS.items()}
    # pico de catch-up: maior bucket de 5 s de ingestão na janela de drenagem
    drain_end = (t_drained or t_end)
    ing_drain = ingest_rows_per_s(None, t_started, drain_end)
    peak = max((c for c in bucketize(ing_drain, t_started, BUCKET_S,
                                     t_started, drain_end).values()),
               default=0)
    max_lag = {}
    for idx, g in enumerate(("clickhouse-gauge", "clickhouse-sum")):
        vals = [s[idx + 1] for s in sampler.samples
                if s[idx + 1] is not None and t0 <= s[0] <= t_end]
        max_lag[g] = max(vals) if vals else None

    return {
        "rep": rep,
        "timestamps": {k: (round(v, 3) if v is not None else None)
                       for k, v in dict(
            t0=t0, t_stop_cmd=t_stop_cmd, t_stopped=t_stopped,
            t_start_cmd=t_start_cmd, t_started=t_started,
            t_drained=t_drained, t_end=t_end).items()},
        "baseline_s": BASELINE_S, "outage_s": OUTAGE_S,
        "recovery_cap_s": RECOVERY_CAP_S,
        "drained": drained,
        "drain_criterion": (
            f"lag <= {LAG_REGIME_MAX} nos dois grupos em 2 amostras "
            "consecutivas e >= 30 s desde o docker start (nível de regime: "
            "lag oscila 0-90 em fluxo contínuo — medido; lag == 0 exato é "
            "insatisfatível). Métrica complementar: taxa de ingestão em "
            f"{DRAIN_RATE_WINDOW_S}s dentro de {int(DRAIN_RATE_TOL*100)}% "
            "da baseline"),
        "baseline_ingest_rate_rows_s": round(baseline_ingest_rate, 2),
        "baseline_event_rate_rows_s": round(baseline_event_rate, 2),
        "post_drain_ingest_rate_rows_s": round(post_rate, 2)
        if post_rate is not None else None,
        "peak_catchup_rows_per_5s": peak,
        "rows_replayed": replayed,
        "time_to_drain_s": round(t_drained - t_started, 1) if drained else None,
        "max_lag": max_lag,
        "event_rows_per_s": evt,
        "ingest_rows_per_s": ing,
        "lag_samples": sampler.samples,  # referência: filtrar por t0..t_end
    }


def run_test(reps: int):
    print("=== Chart 3: Kafka Buffer Replay (Kafka direct) ===", flush=True)
    os.makedirs(RESULTS_DIR, exist_ok=True)
    meta = git_info()
    print(f"  commit {meta['commit']} ({meta['branch']}), "
          f"dirty={meta['dirty_files']} [{meta['dirty_classification']}]",
          flush=True)
    sampler = LagSampler()
    sampler.start()
    t_run0 = time.time()
    summaries = []
    try:
        for rep in range(1, reps + 1):
            elapsed = time.time() - t_run0
            projected = elapsed + BASELINE_S + OUTAGE_S + 60
            if rep > 1 and projected > RUN_BUDGET_S:
                print(f"  rep {rep} pulada: orçamento de {RUN_BUDGET_S}s "
                      f"excedido (projeção {projected:.0f}s)", flush=True)
                break
            data = run_rep(rep, sampler)
            with open(os.path.join(RESULTS_DIR, f"rep_{rep}.json"), "w") as f:
                json.dump(data, f)
            s = {k: v for k, v in data.items()
                 if k not in ("event_rows_per_s", "ingest_rows_per_s",
                              "lag_samples")}
            summaries.append(s)
            print(f"  rep {rep}: replayed={data['rows_replayed']} "
                  f"peak/5s={data['peak_catchup_rows_per_5s']} "
                  f"ttd={data['time_to_drain_s']}s "
                  f"max_lag={data['max_lag']}", flush=True)
    finally:
        sampler.stop()
        docker_cmd("start", "clickhouse")
        wait_for_clickhouse(timeout=120)
    summary = {"meta": dict(meta, reps_completed=len(summaries),
                            elapsed_s=round(time.time() - t_run0, 1),
                            bucket_s=BUCKET_S,
                            fine_window_s=[FINE_BEFORE_S, FINE_AFTER_S]),
               "reps": summaries}
    with open(os.path.join(RESULTS_DIR, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    print(f"OK: {len(summaries)} reps em {summary['meta']['elapsed_s']}s "
          f"-> {RESULTS_DIR}/summary.json", flush=True)


# ─── plot ───────────────────────────────────────────────────────────────────

def plot_charts():
    path = os.path.join(RESULTS_DIR, "summary.json")
    if not os.path.exists(path):
        print("ERROR: no results — run --run first")
        return
    with open(path) as f:
        summary = json.load(f)
    colors = {"clickhouse-gauge": "#1565C0", "clickhouse-sum": "#2E7D32"}
    # rótulos curtos (a legenda cabe na largura da figura de tese)
    lbl = {"clickhouse-gauge": "métricas gauge", "clickhouse-sum": "métricas sum"}
    reps = summary["reps"]
    fig, axes = plt.subplots(len(reps), 4, squeeze=False,
                             figsize=(4.0 * 4, 3.6 * len(reps)))
    for row, s in enumerate(reps):
        with open(os.path.join(RESULTS_DIR, f"rep_{s['rep']}.json")) as f:
            raw = json.load(f)
        ts = s["timestamps"]
        t0, t_stop, t_start = ts["t0"], ts["t_stop_cmd"], ts["t_start_cmd"]
        t_end = ts["t_end"]
        span_stop = t_stop - t0
        span_start = t_start - t0
        # buckets zero-filled na faixa completa da janela (vazios = 0)
        nb_full = int((t_end - t0) // BUCKET_S) + 1
        full_idx = list(range(nb_full))

        def zfilled(per_s: dict, t_ref: float) -> list:
            b = bucketize({int(k): v for k, v in per_s.items()}, t_ref,
                          BUCKET_S, t0, t_end)
            return [b.get(i, 0) for i in full_idx]

        # col 1: intervalo entre exports consecutivos (tempo de evento) por
        # grupo — evidência visual de ausência de lacuna (máx. 6 s << 7,5 s)
        ax = axes[row][0]
        for g in GROUPS:
            secs = sorted(int(k) for k in raw["event_rows_per_s"][g])
            pts = [(b - t0, b - a) for a, b in zip(secs, secs[1:])]
            ax.plot([p[0] for p in pts], [p[1] for p in pts], marker="o",
                    markersize=2.0, linewidth=1.1, color=colors[g],
                    label=lbl[g])
        ax.axhline(7.5, color="#E65100", linestyle="--", linewidth=1.2,
                   label="limiar de lacuna (7,5 s)" if row == 0 else None)
        ax.set_ylim(0, 9)  # máximo medido (6 s) visível, limiar destacado
        # borda da janela: último intervalo censurado pelo fim da janela
        ax.axvspan(t_end - t0 - 10, t_end - t0, color="gray", alpha=0.35,
                   linewidth=0,
                   label="borda da janela (parcial)" if row == 0 else None)
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0, label="ClickHouse parado (comando)")
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1,
                   label="docker start")
        ax.set_title(f"Rep {s['rep']} — intervalo entre exports "
                     "(tempo de evento)", fontsize=9)
        ax.set_ylabel("intervalo entre exports (s)", fontsize=8)
        # col 2: rows por tempo de ingestão (bucket 5 s, BARRAS zero-filled:
        # outage ~0 e burst como pico isolado)
        ax = axes[row][1]
        w = BUCKET_S / 2 - 0.2
        for off, g in ((-BUCKET_S / 4, "clickhouse-gauge"),
                       (BUCKET_S / 4, "clickhouse-sum")):
            vals = zfilled(raw["ingest_rows_per_s"][g], t0)
            ax.bar([i * BUCKET_S + off for i in full_idx], vals, width=w,
                   color=colors[g], align="edge",
                   label=lbl[g] if row == 0 else None)
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0)
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1)
        ax.set_title(f"Rep {s['rep']} — ingestão (bucket {BUCKET_S} s, "
                     "part_log)", fontsize=9)
        # col 3: zoom 1 s da drenagem, rel. RETORNO do docker start (barras
        # zero-filled em cada segundo; chaves de per_s são segundos ABSOLUTOS
        # int — usar int, não t0 float + offset)
        ax = axes[row][2]
        t_ret = ts["t_started"]
        lo, hi = int(t_ret - FINE_BEFORE_S), int(t_ret + FINE_AFTER_S)
        secs = list(range(lo, hi + 1))
        for off, g in ((-0.5, "clickhouse-gauge"), (0.0, "clickhouse-sum")):
            per_s = {int(k): v for k, v
                     in raw["ingest_rows_per_s"][g].items()}
            vals = [per_s.get(sec, 0) for sec in secs]
            ax.bar([sec - t_ret + off for sec in secs], vals, width=0.48,
                   color=colors[g], align="edge",
                   label=lbl[g] if row == 0 else None)
        ax.axvline(0, color="red", linestyle="--", linewidth=1,
                   label="docker start" if row == 0 else None)
        if s["time_to_drain_s"] is not None:
            ax.axvline(s["time_to_drain_s"], color="gray", linestyle=":",
                       linewidth=1.2,
                       label="drenado (critério)" if row == 0 else None)
        ax.set_title(f"Rep {s['rep']} — drenagem (1 s, rel. start)",
                     fontsize=9)
        # col 4: lag ao longo do tempo
        ax = axes[row][3]
        for gi, g in enumerate(GROUPS):
            pts = [(smp[0] - t0, smp[gi + 1]) for smp in raw["lag_samples"]
                   if t0 <= smp[0] <= t_end and smp[gi + 1] is not None]
            if pts:
                ax.plot([p[0] for p in pts], [p[1] for p in pts],
                        color=colors[g], linewidth=1.2, label=f"lag {lbl[g]}")
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0)
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1)
        ax.set_title(f"Rep {s['rep']} — lag dos consumer groups",
                     fontsize=9)
        ax.set_ylabel("mensagens não consumidas", fontsize=8)
        for col, ax in enumerate(axes[row]):
            ax.set_xlabel("tempo desde o retorno do docker start (s)"
                          if col == 2 else
                          "tempo desde o início da janela (s)", fontsize=7)
            ax.tick_params(labelsize=7)
    # ── figuras por repetição (2x2, 6,3x4,8, formato de figura) ──
    import numpy as np

    def _data_check(fig, name):
        """Por axes: nº de pontos/barras/linhas, faixa x/y dos DADOS vs
        limites; FALHA sem dados, y constante-zero indevido ou dados fora."""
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

    # limites compartilhados: derivados da rep 1 (janelas ~idênticas;
    # reps 2 usa os MESMOS limites — declarado)
    def rep_limits():
        s = reps[0]
        with open(os.path.join(RESULTS_DIR, f"rep_{s['rep']}.json")) as f:
            raw = json.load(f)
        ts = s["timestamps"]
        t0, t_end = ts["t0"], ts["t_end"]
        t_ret = ts["t_started"]
        ymax_ing = 0.0
        for g in GROUPS:
            for v in raw["ingest_rows_per_s"][g].values():
                ymax_ing = max(ymax_ing, float(v))
        ymax_lag = 0.0
        for smp in raw["lag_samples"]:
            for gi in range(2):
                if smp[gi + 1] is not None:
                    ymax_lag = max(ymax_lag, smp[gi + 1])
        return {"x0": -60.0, "x1": t_end - t0, "ing": ymax_ing * 1.15,
                "lag": ymax_lag * 1.15,
                "drain_lo": -FINE_BEFORE_S, "drain_hi": FINE_AFTER_S,
                "drain_y": max(float(v) for g in GROUPS
                               for v in raw["ingest_rows_per_s"][g].values())
                * 1.15}

    LIM = rep_limits()

    for row, s in enumerate(reps):
        with open(os.path.join(RESULTS_DIR, f"rep_{s['rep']}.json")) as f:
            raw = json.load(f)
        ts = s["timestamps"]
        t0, t_stop, t_start = ts["t0"], ts["t_stop_cmd"], ts["t_start_cmd"]
        t_end = ts["t_end"]
        span_stop, span_start = t_stop - t0, t_start - t0
        nb_full = int((t_end - t0) // BUCKET_S) + 1
        full_idx = list(range(nb_full))

        def zfilled(per_s):
            b = bucketize({int(k): v for k, v in per_s.items()}, t0,
                          BUCKET_S, t0, t_end)
            return [b.get(i, 0) for i in full_idx]

        fig, axs = plt.subplots(2, 2, figsize=(6.3, 4.8),
                                layout="constrained")
        # (a) intervalo entre exports (tempo de evento)
        ax = axs[0][0]
        for g in GROUPS:
            secs = sorted(int(k) for k in raw["event_rows_per_s"][g])
            pts = [(b - t0, b - a) for a, b in zip(secs, secs[1:])]
            ax.plot([p[0] for p in pts], [p[1] for p in pts], marker="o",
                    markersize=2.5, linewidth=1.0, color=colors[g],
                    label=lbl[g])
        ax.axhline(7.5, color="#E65100", linestyle="--", linewidth=1.2,
                   label="limiar de lacuna (7,5 s)")
        ax.set_ylim(0, 9)
        ax.set_xlim(LIM["x0"], t_end - t0 + 3)
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0, label="ClickHouse parado")
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1,
                   label="docker start")
        ax.set_ylabel("intervalo (s)", fontsize=9)
        _few_xticks(ax)
        ax.tick_params(labelsize=8)
        # (b) ingestão (barras 5 s, zero-filled)
        ax = axs[0][1]
        w = BUCKET_S / 2 - 0.2
        for off, g in ((-BUCKET_S / 4, "clickhouse-gauge"),
                       (BUCKET_S / 4, "clickhouse-sum")):
            vals = zfilled(raw["ingest_rows_per_s"][g])
            ax.bar([i * BUCKET_S + off for i in full_idx], vals, width=w,
                   color=colors[g], align="edge", label=lbl[g])
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0)
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1)
        ax.set_ylim(0, LIM["ing"])
        # x até o fim da JANELA DESTA rep (+ meia barra), início comum
        ax.set_xlim(LIM["x0"], t_end - t0 + 3)
        ax.set_ylabel("linhas / 5 s", fontsize=9)
        _few_xticks(ax)
        ax.tick_params(labelsize=8)
        # (c) zoom 1 s da drenagem (rel. retorno do docker start)
        ax = axs[1][0]
        t_ret = ts["t_started"]
        lo, hi = int(t_ret - FINE_BEFORE_S), int(t_ret + FINE_AFTER_S)
        secs = list(range(lo, hi + 1))
        for off, g in ((-0.5, "clickhouse-gauge"), (0.0, "clickhouse-sum")):
            per_s = {int(k): v for k, v
                     in raw["ingest_rows_per_s"][g].items()}
            vals = [per_s.get(sec, 0) for sec in secs]
            ax.bar([sec - t_ret + off for sec in secs], vals, width=0.48,
                   color=colors[g], align="edge", label=lbl[g])
        ax.axvline(0, color="red", linestyle="--", linewidth=1,
                   label="docker start")
        if s["time_to_drain_s"] is not None:
            ax.axvline(s["time_to_drain_s"], color="gray", linestyle=":",
                       linewidth=1.2, label="drenado (critério)")
        # margem: barras começam em sec-t_ret-0,5 e t_ret é fracionário
        ax.set_xlim(lo - t_ret - 1.2, hi - t_ret + 1.2)
        ax.set_ylim(0, LIM["drain_y"])
        ax.set_ylabel("linhas / s", fontsize=9)
        _few_xticks(ax)
        ax.tick_params(labelsize=8)
        # (d) lag
        ax = axs[1][1]
        for gi, g in enumerate(GROUPS):
            pts = [(smp[0] - t0, smp[gi + 1]) for smp in raw["lag_samples"]
                   if t0 <= smp[0] <= t_end and smp[gi + 1] is not None]
            if pts:
                ax.plot([p[0] for p in pts], [p[1] for p in pts],
                        color=colors[g], linewidth=1.1, label=f"lag {lbl[g]}")
        ax.axvspan(span_stop, span_start, color="red", alpha=0.10,
                   linewidth=0)
        ax.axvline(span_start, color="red", linestyle="--", linewidth=1)
        ax.set_xlim(LIM["x0"], t_end - t0 + 3)
        ax.set_ylim(0, LIM["lag"])
        ax.set_ylabel("mensagens", fontsize=9)
        _few_xticks(ax)
        ax.tick_params(labelsize=8)
        for axx in axs.flat:
            axx.set_xlabel("tempo (s)", fontsize=8)
        # rótulos de painel fora da área de dados
        for letra, axx in zip("abcd", [axs[0][0], axs[0][1],
                                       axs[1][0], axs[1][1]]):
            axx.text(0.0, 1.04, f"({letra})", transform=axx.transAxes,
                     fontsize=9, va="bottom", ha="left")
        # legenda única abaixo (dedup)
        by_label = {}
        for axx in axs.flat:
            for h, l in zip(*axx.get_legend_handles_labels()):
                by_label.setdefault(l, h)
        fig.legend(by_label.values(), by_label.keys(),
                   loc="outside lower center", ncols=3, fontsize=8,
                   frameon=False)
        base = os.path.join(OUTPUT_DIR, f"03_kafka_buffer_replay_rep{s['rep']}")
        for ext in ("png", "pdf"):
            fig.savefig(f"{base}.{ext}", dpi=300)
            print(f"Panel saved: {base}.{ext}")
        _data_check(fig, f"03_rep{s['rep']}")
        _text_check(fig, f"03_rep{s['rep']}")
        plt.close(fig)

    # ── combinada (mantida; aprovada anteriormente) ──
    # ATENÇÃO: o loop por-rep acima rebinda `fig`; recuperar a figura
    # combinada via `axes` (bug real: a combinada estava sendo salva com
    # o conteúdo da rep 2 e nunca era fechada)
    cfig = axes[0][0].figure
    by_label = {}
    for row_axes in axes:
        for ax in row_axes:
            for h, l in zip(*ax.get_legend_handles_labels()):
                by_label.setdefault(l, h)
    cfig.legend(by_label.values(), by_label.keys(), loc="lower center",
                bbox_to_anchor=(0.5, 0.02), ncol=3, fontsize=7.5,
                frameon=False)
    cfig.tight_layout(rect=[0, 0.07, 1, 1])
    for ext in ("png", "pdf"):
        out = os.path.join(OUTPUT_DIR, f"03_kafka_buffer_replay.{ext}")
        cfig.savefig(out, dpi=300, bbox_inches="tight")
        print(f"Chart saved: {out}")
    plt.close(cfig)


# ─── CLI ────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if "--run" in sys.argv:
        reps = int(sys.argv[sys.argv.index("--reps") + 1]) \
            if "--reps" in sys.argv else 2
        run_test(reps)
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage:")
        print("  python 03_kafka_buffer_replay.py --run [--reps 2]")
        print("  python 03_kafka_buffer_replay.py --plot")
