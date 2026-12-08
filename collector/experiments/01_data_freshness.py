"""
01: Frescor dos dados ao longo da cadeia (Kafka direct)

HIPÓTESE (escrita ANTES da execução): o atraso total do degrau de tráfego
(0 -> 20 Mbit/s) até a primeira mudança de valor visível ao consumidor
fica entre 5 e 25 s, com piso de ~5 s por construção: o contador só
avança na atualização das estatísticas OVSDB (5 s), e a cadeia soma a
amostragem do adaptador (5 s), a grade de exportação (5 s) e o bloco do
Kafka engine (~5-7 s). As linhas com valor repetido provam entrega, não
frescor; o sinal honesto é a primeira MUDANÇA de valor.

Evento controlado: degrau iperf UDP 0 -> 20 Mbit/s (cl0 -> ds0, fluxos
manuais, porta s0s1/received). TEMPO DO EVENTO = o primeiro segundo em
que o contador kernel (sampler 1 s) sobe acima do ruído, NÃO a hora do
comando iperf; o ramp do iperf é registrado. N>=8 eventos, cada um com
idle ~20 s + offset aleatório 0-5 s antes do degrau (amostra a fase
relativa aos três grids de 5 s), 40 s de hold.

Etapas com timestamp REAL (mesmo relógio do host — contêineres Docker
compartilham o CLOCK_REALTIME do kernel):
  - kernel: sampler 1 s (referência do evento);
  - estatísticas OVSDB: sampler 1 s (degrau visível);
  - notificação gNMI: log do probe (python3 -m collector.gnmi_client),
    ts da notificação em ns (adaptador) — o probe é um SEGUNDO assinante,
    proxy da subscrição do coletor (não verificado);
  - hora do export: TimeUnix da primeira linha mudada — PROXY rotulado
    (para sums é o fim da janela de agregação, kafka_exporter.py:87-88);
  - insert: system.part_log NewPart (resolução 1 s, blocos de ~5-7 s);
  - visibilidade ao consumidor: polling 1 s da MESMA consulta do
    supervisor (argMax(Value, TimeUnix)) — RESULTADO PRINCIPAL. O ciclo
    do supervisor (5 s, services.py:15) é fato de código, não medido.
OVSDB-update 5 s / sample do adaptador 5 s / grade de export 5 s / bloco
Kafka: intervalos ESPERADOS ("hipótese pelas grades de 5 s"), não medidos
— sem decomposição forçada em cinco partes.

Piloto (evento 1): se a mudança não ficar visível na consulta do
supervisor em 60 s desde o degrau, PARAR e reportar.

Pré-requisitos: 4 devices / 8 links / série sdn.port.bytes da porta alvo
coberta (loteria do bring-up; retry declarado) / probe recebendo updates.
Orçamento: <= 20 min (rebuild ~5, verificação ~1, 8 eventos ~8,5,
captura ~0,5). Dados brutos salvos DENTRO do fixture antes do teardown.

Run:  sudo ../../venv/bin/python3 01_data_freshness.py --run
Plot: python3 01_data_freshness.py --plot
Saída: output/results/01_freshness/ + output/01_data_freshness.{png,pdf}
"""
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

from _utils import ch_query
import scenario

plt = None

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "output", "results", "01_freshness")
DEV_S0 = "of:0000000000000001"
TARGET_IFACE = "s0s1"
RATE_M = 20
HOLD_S = 40
IDLE_S = 20
OFFSET_MAX_S = 5
N_EVENTS = 8
VIS_TIMEOUT_S = 60
RISE_THRESHOLD = 200_000  # bytes num intervalo de 1 s = acima do ruído
VIS_THRESHOLD = 100_000   # bytes acima do baseline: 3 ordens de grandeza
# acima do ruído de fundo medido (~centenas de bytes/export no idle) e
# abaixo do menor degrau realista de tráfego (0,1 s a 20 Mbit/s ≈ 0,25 MB)
RANDOM_SEED = 20261110
MAX_ATTEMPTS = 2


def sh(*args, timeout=60):
    return subprocess.run(list(args), capture_output=True, text=True,
                          timeout=timeout)


def docker(*args, timeout=60):
    return sh("docker", *args, timeout=timeout)


def onos_get(path):
    import requests
    r = requests.get(f"http://localhost:8181/onos/v1{path}",
                     auth=("onos", "rocks"), timeout=15)
    r.raise_for_status()
    return r.json()


def ts():
    return round(time.time(), 3)


def container_ip(name):
    r = docker("inspect", "-f",
               "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name)
    return r.stdout.strip()


class Sampler(threading.Thread):
    """Amostra uma fonte a cada ~1 s com timestamp do host (valor int)."""

    def __init__(self, fn, path):
        super().__init__(daemon=True)
        self.fn, self.path = fn, path
        self.latest = None
        self._halt = threading.Event()
        self._f = open(path, "w")

    def run(self):
        while not self._halt.is_set():
            t = time.time()
            try:
                v = self.fn()
                if v is not None:
                    self._f.write(f"{t:.3f} {v}\n")
                    self._f.flush()
                    self.latest = (t, v)
            except Exception:
                pass
            self._halt.wait(1.0)

    def stop(self):
        self._halt.set()
        try:
            if self.is_alive():
                self.join(timeout=20)
        finally:
            try:
                self._f.close()
            except Exception:
                pass


class VisibilityPoller(threading.Thread):
    """Polling 1 s da consulta do supervisor: argMax(Value, TimeUnix)."""

    def __init__(self, port, path):
        super().__init__(daemon=True)
        self.port = port
        self.latest = None
        self._halt = threading.Event()
        self._f = open(path, "w")

    def _query(self):
        rows = ch_query(
            "SELECT argMax(Value, TimeUnix) AS v FROM otel_metrics_sum "
            "WHERE MetricName = 'sdn.port.bytes' "
            f"AND Attributes['device_id'] = '{DEV_S0}' "
            f"AND Attributes['port'] = '{self.port}' "
            "AND Attributes['direction'] = 'received'")
        return float(rows[0]["v"]) if rows and rows[0]["v"] is not None \
            else None

    def run(self):
        while not self._halt.is_set():
            t = time.time()
            try:
                v = self._query()
                if v is not None:
                    self._f.write(f"{t:.3f} {v}\n")
                    self._f.flush()
                    self.latest = (t, v)
            except Exception:
                pass
            self._halt.wait(1.0)

    def stop(self):
        self._halt.set()
        try:
            if self.is_alive():
                self.join(timeout=20)
        finally:
            try:
                self._f.close()
            except Exception:
                pass


def kernel_rx():
    r = docker("exec", "s0", "cat",
               f"/sys/class/net/{TARGET_IFACE}/statistics/rx_bytes",
               timeout=15)
    return int(r.stdout.strip()) if r.returncode == 0 else None


OVS_STAT_RE = re.compile(r"rx_bytes=(\d+)")


def ovsdb_rx():
    r = docker("exec", "s0", "ovs-vsctl", "get", "Interface", TARGET_IFACE,
               "statistics", timeout=15)
    m = OVS_STAT_RE.search(r.stdout)
    return int(m.group(1)) if m else None


def load_series(path):
    out = []
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 2:
                try:
                    out.append((float(p[0]), float(p[1])))
                except ValueError:
                    pass
    out.sort()
    return out


GNMI_RE = re.compile(r"UPDATE\s+path=(\S+)\s+value=(\d+)\s+iface=(\S+)"
                     r"\s+target=(\S*)\s+ts=(\d+)")


def load_gnmi_octets(path, iface=TARGET_IFACE):
    """[(ts_notificacao_s, valor)] das folhas in-octets da iface alvo."""
    out = []
    with open(path) as f:
        for line in f:
            m = GNMI_RE.search(line)
            if m and "in-octets" in m.group(1) and m.group(3) == iface \
                    and "/state/rate/" not in m.group(1):
                out.append((int(m.group(5)) / 1e9, int(m.group(2))))
    out.sort()
    return out


def coverage_port():
    """Porta OF de s0s1 (ONOS) e se ela tem série sdn.port.bytes received."""
    ports = onos_get(f"/devices/{DEV_S0}/ports")["ports"]
    ofport = None
    for p in ports:
        if (p.get("annotations") or {}).get("portName") == TARGET_IFACE:
            ofport = p.get("port")
    if ofport is None:
        return None, []
    combos = ch_query(
        "SELECT Attributes['port'] AS p, Attributes['direction'] AS d, "
        "count() AS c FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND Attributes['device_id'] = '{DEV_S0}' GROUP BY p, d")
    return ofport, combos


def verify():
    out = {}
    out["n_devices"] = len(onos_get("/devices")["devices"])
    out["n_links_active"] = sum(
        1 for l in onos_get("/links")["links"]
        if l.get("state") == "ACTIVE")
    now = int(time.time())
    pcov = ch_query(
        "SELECT count() AS c FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({now - 60}, 9)")
    out["port_rows_last_60s"] = int(pcov[0]["c"]) if pcov else 0
    out["ok"] = (out["n_devices"] == 4 and out["n_links_active"] == 8
                 and out["port_rows_last_60s"] > 0)
    return out


def git_info():
    def g(*a):
        return sh("git", *a).stdout.strip()
    dirty = [l for l in g("status", "--porcelain").splitlines() if l.strip()]
    app = [l for l in dirty
           if not l.split()[-1].startswith(("collector/experiments/",
                                            ".gitignore"))]
    return {"commit": g("rev-parse", "--short", "HEAD"),
            "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty_files": len(dirty),
            "dirty_application_files": len(app),
            "dirty_classification":
                "nenhum arquivo de aplicação" if not app else str(app[:5])}


def run_phase(res_dir):
    out = {"t_phase0": ts()}
    samplers = []
    poller = None
    probe = None
    try:
        r = sh(sys.executable, "_manual_flows.py", "--install")
        print(f"[01] fluxos: rc={r.returncode}", flush=True)
        docker("exec", "ds0", "iperf3", "-s", "-D")

        ofport, combos = coverage_port()
        out["ofport_s0s1"] = ofport
        out["s0_series_combos"] = combos
        covered = ofport is not None and any(
            c["p"] == str(ofport) and c["d"] == "received" for c in combos)
        print(f"[01] s0s1 ofport={ofport}, coberto={covered}", flush=True)
        if not covered:
            out["aborted"] = "sem cobertura gNMI de s0s1"
            return out

        out["verify"] = verify()
        print(f"[01] verify: {out['verify']}", flush=True)
        if not out["verify"]["ok"]:
            out["aborted"] = f"verificação prévia falhou: {out['verify']}"
            return out

        # samplers 1 s + polling de visibilidade + probe gNMI
        sk = Sampler(kernel_rx, os.path.join(res_dir, "kernel_s0s1.log"))
        so = Sampler(ovsdb_rx, os.path.join(res_dir, "ovsdb_s0s1.log"))
        sk.start(); so.start()
        samplers = [sk, so]
        poller = VisibilityPoller(
            ofport, os.path.join(res_dir, "visibility_poll.log"))
        poller.start()
        host = container_ip("s0")
        out["gnmi_probe_host"] = host
        plog = open(os.path.join(res_dir, "gnmi_stream_s0.log"), "w")
        probe = subprocess.Popen(
            ["docker", "exec", "collector", "python3", "-m",
             "collector.gnmi_client", host],
            stdout=plog, stderr=subprocess.STDOUT)
        time.sleep(10)
        probe_alive = probe.poll() is None
        n_upd = 0
        with open(os.path.join(res_dir, "gnmi_stream_s0.log")) as f:
            n_upd = sum(1 for line in f if "UPDATE" in line)
        out["probe_updates_first_10s"] = n_upd
        print(f"[01] probe: alive={probe_alive}, updates_10s={n_upd}",
              flush=True)
        if not probe_alive or n_upd == 0:
            out["aborted"] = "probe gNMI sem updates"
            return out
        if poller.latest is None:
            out["aborted"] = "polling de visibilidade sem resposta"
            return out

        # --- N eventos: idle -> offset aleatório -> degrau 40 s ---
        rng = random.Random(RANDOM_SEED)
        out["events"] = []
        for i in range(1, N_EVENTS + 1):
            idle = IDLE_S + rng.random() * OFFSET_MAX_S
            time.sleep(idle)
            baseline_vis = poller.latest[1] if poller.latest else None
            t_iperf = ts()
            r = docker("exec", "cl0", "iperf3", "-u", "-b", f"{RATE_M}M",
                       "-l", "1400", "-t", str(HOLD_S), "-c", "192.168.0.1",
                       timeout=HOLD_S + 20)
            t_iperf_end = ts()
            # espera a visibilidade (máx. 60 s desde o degrau)
            t_vis = None
            while time.time() < t_iperf + VIS_TIMEOUT_S:
                if poller.latest and baseline_vis is not None \
                        and poller.latest[1] > baseline_vis:
                    t_vis = poller.latest[0]
                    break
                time.sleep(1.0)
            ev = {"event": i, "idle_s": round(idle, 1),
                  "t_iperf": t_iperf, "t_iperf_end": t_iperf_end,
                  "baseline_vis": baseline_vis, "t_visible": t_vis}
            out["events"].append(ev)
            print(f"[01] evento {i}/{N_EVENTS}: iperf rc={r.returncode}, "
                  f"visivel={'-' if t_vis is None else round(t_vis - t_iperf, 1)}s",
                  flush=True)
            if i == 1 and t_vis is None:
                out["aborted"] = ("piloto: mudança não visível na consulta "
                                  f"do supervisor em {VIS_TIMEOUT_S} s")
                return out
        out["t_measure_end"] = ts()

        # --- captura DENTRO do fixture (antes do teardown) ---
        t0 = int(out["t_phase0"]) - 5
        t1 = int(out["t_measure_end"]) + 2
        rows = ch_query(
            "SELECT toUnixTimestamp(TimeUnix) AS t, Value AS v "
            "FROM otel_metrics_sum "
            "WHERE MetricName = 'sdn.port.bytes' "
            f"AND Attributes['device_id'] = '{DEV_S0}' "
            f"AND Attributes['port'] = '{ofport}' "
            "AND Attributes['direction'] = 'received' "
            f"AND TimeUnix >= toDateTime64({t0}, 9) "
            f"AND TimeUnix <= toDateTime64({t1}, 9) ORDER BY t")
        out["ch_series_rows"] = rows
        parts = ch_query(
            "SELECT toUnixTimestamp(event_time) AS t, table, rows AS r "
            "FROM system.part_log "
            "WHERE database = 'otel' AND event_type = 'NewPart' "
            f"AND event_time >= toDateTime({t0}) "
            f"AND event_time <= toDateTime({t1}) ORDER BY t")
        out["part_log_new_parts"] = parts
        print(f"[01] captura: {len(rows)} linhas da série, "
              f"{len(parts)} NewParts", flush=True)
        return out
    finally:
        for s in samplers:
            try:
                s.stop()
            except Exception as e:
                print(f"[01] erro ao parar sampler: {e}", flush=True)
        if poller:
            try:
                poller.stop()
            except Exception:
                pass
        if probe:
            try:
                probe.terminate()
            except Exception:
                pass
        docker("exec", "cl0", "pkill", "-INT", "iperf3")
        docker("exec", "ds0", "pkill", "iperf3")
        print("[01] finally: samplers/poller/probe/iperf encerrados",
              flush=True)


# --- análise ----------------------------------------------------------------

def first_rise(series, t_after, threshold=RISE_THRESHOLD):
    """Primeira amostra após t_after cujo delta vs anterior > threshold."""
    for (t1, v1), (t2, v2) in zip(series, series[1:]):
        if t2 >= t_after and v2 - v1 > threshold:
            return t2
    return None


def first_value_rise(series, t_after, threshold=0):
    """Idem para séries de valor (probe/CH): primeira subida de valor."""
    for (t1, v1), (t2, v2) in zip(series, series[1:]):
        if t2 >= t_after and v2 - v1 > threshold:
            return t2
    return None


def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def dist(xs):
    return {"mediana": round(median(xs), 1) if xs else None,
            "min": round(min(xs), 1) if xs else None,
            "max": round(max(xs), 1) if xs else None,
            "pontos": [round(x, 1) for x in xs]}


def analyze(res_dir, res):
    k = load_series(os.path.join(res_dir, "kernel_s0s1.log"))
    o = load_series(os.path.join(res_dir, "ovsdb_s0s1.log"))
    g = load_gnmi_octets(os.path.join(res_dir, "gnmi_stream_s0.log"))
    vis = load_series(os.path.join(res_dir, "visibility_poll.log"))
    ch = [(int(r["t"]), float(r["v"])) for r in res["ch_series_rows"]]

    per_event = []
    for ev in res["events"]:
        t_iperf = ev["t_iperf"]
        t_event = first_rise(k, t_iperf - 2)
        t_ovsdb = first_rise(o, t_iperf - 2)
        # ruído de fundo (centenas de bytes/export no idle) exige limiar:
        # primeira subida ACIMA do baseline por > VIS_THRESHOLD
        t_gnmi = first_value_rise(g, t_iperf - 2, threshold=VIS_THRESHOLD)
        t_export = first_value_rise(ch, t_iperf - 2, threshold=VIS_THRESHOLD)
        base = ev["baseline_vis"]
        t_vis = next((t for t, v in vis
                      if t >= t_iperf - 2 and base is not None
                      and v - base > VIS_THRESHOLD), None)
        d = {"event": ev["event"],
             "ramp_s": round(t_event - t_iperf, 1) if t_event else None,
             "t_event": t_event,
             # marcador do run loop: limitado por baixo pelo hold bloqueante
             # do iperf (a checagem só roda após os 40 s) — só confirmação,
             # o tempo real vem do log do poller (t_vis acima)
             "marcador_visivel_s": (round(ev["t_visible"] - t_iperf, 1)
                                    if ev.get("t_visible") else None)}
        if t_event:
            d["d_ovsdb"] = round(t_ovsdb - t_event, 1) if t_ovsdb else None
            d["d_gnmi"] = round(t_gnmi - t_event, 1) if t_gnmi else None
            d["d_export_proxy"] = (round(t_export - t_event, 1)
                                   if t_export else None)
            d["d_visivel"] = round(t_vis - t_event, 1) if t_vis else None
        per_event.append(d)
    res["por_evento"] = per_event

    def col(name):
        return [e[name] for e in per_event
                if e.get(name) is not None]

    res["distribuicoes"] = {
        "ramp_iperf": dist(col("ramp_s")),
        "ovsdb": dist(col("d_ovsdb")),
        "gnmi_notificacao": dist(col("d_gnmi")),
        "export_proxy": dist(col("d_export_proxy")),
        "visivel_ao_consumidor": dist(col("d_visivel")),
    }

    # blocos part_log próximos de cada evento (bound do insert)
    parts = [(int(p["t"]), p["table"], int(p["r"]))
             for p in res["part_log_new_parts"]]
    blocos = []
    for e in per_event:
        if not e.get("t_event"):
            continue
        near = [(t - e["t_event"], r) for t, tbl, r in parts
                if e["t_event"] <= t <= e["t_event"] + 40
                and tbl == "otel_metrics_sum"]
        blocos.append({"event": e["event"],
                       "newparts_sum_40s": [(round(dt, 1), r)
                                            for dt, r in near]})
    res["part_log_por_evento"] = blocos

    # baseline idle: fração de polls com mudança nas janelas quietas
    quiet = []
    evs = res["events"]
    for i, ev in enumerate(evs):
        t_start = evs[i - 1]["t_iperf_end"] + 3 if i > 0 \
            else res["t_phase0"]
        t_end = ev["t_iperf"] - 1
        if t_end > t_start:
            quiet.append((t_start, t_end))
    n_polls = n_changes = 0
    for (t1, v1), (t2, v2) in zip(vis, vis[1:]):
        if any(a <= t2 <= b for a, b in quiet):
            n_polls += 1
            if v2 != v1:
                n_changes += 1
    res["idle_baseline"] = {
        "polls_em_janela_quieta": n_polls,
        "polls_com_mudanca": n_changes,
        "fracao_com_mudanca": round(n_changes / n_polls, 4) if n_polls
        else None}
    # cadência do probe com valores repetidos nas janelas quietas
    gaps = [t2 - t1 for (t1, v1), (t2, v2) in zip(g, g[1:])
            if v2 == v1 and any(a <= t2 <= b for a, b in quiet)]
    res["idle_baseline"]["cadencia_probe_s"] = dist(gaps)

    # veredito da hipótese (5-25 s; piso ~5 s por construção)
    dv = res["distribuicoes"]["visivel_ao_consumidor"]
    med = dv["mediana"]
    if med is None:
        res["veredito_hipotese"] = "sem eventos visíveis — hipótese não testada"
    elif 5 <= med <= 25:
        res["veredito_hipotese"] = ("mediana dentro do intervalo previsto "
                                    "(5-25 s)")
    else:
        res["veredito_hipotese"] = (f"mediana {med} s FORA do intervalo "
                                    "previsto (5-25 s) — hipótese refutada "
                                    "nos seus números")


def run_test():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== 01: frescor dos dados ao longo da cadeia ===", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[01] tentativa {attempt}/{MAX_ATTEMPTS}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[01] scenario pronto: {s.num_devices} devices", flush=True)
            try:
                res = run_phase(RESULTS_DIR)
            except Exception as e:
                import traceback
                res = {"aborted": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-2000:]}
                print(f"[01] ERRO: {res['aborted']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["attempt"] = attempt
            res["meta"]["retries_declarados"] = attempt - 1
            res["meta"]["n_eventos"] = N_EVENTS
            res["meta"]["duracao_eventos_s"] = N_EVENTS * (IDLE_S + HOLD_S
                                                           + OFFSET_MAX_S / 2)
            if res.get("aborted") and attempt < MAX_ATTEMPTS:
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[01] abortou ({res['aborted']}) — re-subindo",
                      flush=True)
                continue
            if not res.get("aborted"):
                analyze(RESULTS_DIR, res)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[01] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted"):
        print("run abortado — sem plot")
        return
    dists = s["distribuicoes"]
    all_stages = [("ovsdb", "estatísticas OVSDB"),
                  ("gnmi_notificacao", "notificação gNMI"),
                  ("export_proxy", "hora registrada na linha (proxy)"),
                  ("visivel_ao_consumidor", "visível ao consumidor")]
    # pula etapas sem pontos medidos (ex.: gNMI quando o probe é one-shot)
    stages = [(k, lbl) for k, lbl in all_stages
              if dists.get(k) and dists[k]["pontos"]]

    def _fig_text_overlaps(fig, name, max_print=10):
        """Pares de textos com bbox sobreposto (>4 px²); só ticks na vista."""
        fig.canvas.draw()
        r = fig.canvas.get_renderer()
        items = []
        for ax in fig.axes:
            x0, x1 = ax.get_xlim()
            y0, y1 = ax.get_ylim()
            for a in ax.texts:
                if a.get_text():
                    items.append((a, a.get_window_extent(r)))
            for a, val in zip(ax.get_xticklabels(), ax.get_xticks()):
                if a.get_text() and x0 <= val <= x1:
                    items.append((a, a.get_window_extent(r)))
            for a, val in zip(ax.get_yticklabels(), ax.get_yticks()):
                if a.get_text() and y0 <= val <= y1:
                    items.append((a, a.get_window_extent(r)))
            for lbl in (ax.xaxis.label, ax.yaxis.label):
                if lbl.get_text():
                    items.append((lbl, lbl.get_window_extent(r)))
            leg = ax.get_legend()
            if leg:
                for a in leg.get_texts():
                    items.append((a, a.get_window_extent(r)))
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

    # figura única em formato de figura (6,3 x 3,6), SEM nomes internos
    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    xs_all, ys_all = [], []
    for i, (key, label) in enumerate(stages):
        pts = dists[key]["pontos"]
        x = [i] * len(pts)
        ax.scatter(x, pts, s=18, color="#1565C0", zorder=3,
                   label="eventos (atraso)" if i == 0 else None)
        med = dists[key]["mediana"]
        if med is not None:
            ax.hlines(med, i - 0.25, i + 0.25, color="#E65100",
                      linewidth=1.6, zorder=4,
                      label="mediana" if i == 0 else None)
        xs_all += x
        ys_all += pts
    ax.set_xticks(range(len(stages)))
    ax.set_xticklabels([lbl for _, lbl in stages], fontsize=9)
    ax.set_ylabel("atraso desde o evento (s)", fontsize=9)
    ax.tick_params(labelsize=9)
    ax.set_ylim(0, None)
    ax.set_xlim(-0.5, len(stages) - 0.5)
    ax.set_title("Atraso do degrau de tráfego até a primeira mudança "
                 "de valor, por etapa da cadeia", fontsize=9)
    # legenda ABAIXO dos eixos (2 colunas), sem cobrir dados
    fig.legend(loc="outside lower center", ncols=2, fontsize=9,
               framealpha=0.9)
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "01_data_freshness")
    for ext in ("png", "pdf"):
        fig.savefig(f"{base}.{ext}", dpi=300)
        print(f"Chart saved: {base}.{ext}")
    n = len(ax.collections) + len(ax.lines)
    print(f"  [artistas] 01: {n} (collections+lines)")
    if n == 0 or not ys_all:
        raise RuntimeError("01: axes sem dados")
    # data check: todos os pontos dentro dos limites
    for coll in ax.collections:
        for off in coll.get_offsets():
            if not (ax.get_xlim()[0] <= off[0] <= ax.get_xlim()[1]
                    and ax.get_ylim()[0] <= off[1] <= ax.get_ylim()[1]):
                raise RuntimeError("01: ponto fora dos limites")
    _fig_text_overlaps(fig, "01")
    fig.canvas.draw()
    legs = ([ax.get_legend()] if ax.get_legend() else []) + list(fig.legends)
    for leg in legs:
        bb = leg.get_window_extent(fig.canvas.get_renderer())
        fbb = fig.get_window_extent(fig.canvas.get_renderer())
        if not (bb.x0 >= fbb.x0 and bb.x1 <= fbb.x1
                and bb.y0 >= fbb.y0 and bb.y1 <= fbb.y1):
            print("PROBLEMA: legenda fora da figura")
        if bb.overlaps(ax.get_window_extent(fig.canvas.get_renderer())):
            print("PROBLEMA: legenda sobrepõe a área de dados")
    plt.close(fig)


if __name__ == "__main__":
    if "--run" in sys.argv:
        run_test()
    elif "--reanalyze" in sys.argv:
        with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
            res = json.load(f)
        analyze(RESULTS_DIR, res)
        json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"), "w"),
                  indent=2, default=str)
        print(f"[01] reanalisado -> {RESULTS_DIR}/summary.json")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 01_data_freshness.py --run | --plot")
