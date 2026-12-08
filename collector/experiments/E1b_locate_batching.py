"""
E1b: Localizar onde nascem os lotes do contador de porta (Kafka direct)

Um hold de 60 s a 20 Mbit/s (fluxos manuais, caminho cl0->ds0) amostrando a
1 s, em paralelo, as QUATRO visões do mesmo contador rx de s0s1:
  (1) kernel:        /sys/class/net/s0s1/statistics/rx_bytes (thread, 1/s)
  (2) OVSDB:         docker exec s0 ovs-vsctl get Interface s0s1 statistics
  (3) stream gNMI:   probe collector.gnmi_client apontado ao DEVICE s0
                     (host via docker inspect), log com ts unix
  (4) ClickHouse:    sdn.port.bytes (s0, porta do s0s1, received)

Também lê other_config:stats-update-interval do Open_vSwitch (default
5000 ms) e o intervalo de amostra gNMI do coletor (GNMI_SAMPLE_INTERVAL_NS,
default 5 s) e reporta ambos.

Conclusão suportada (única): lotes JÁ nas estatísticas OVSDB (fonte) / só no
stream gNMI (adaptador) / só no ClickHouse (exportação) / não localizado.
Hipótese a declarar se os passos forem 0/1/2 intervalos: batimento entre os
dois relógios de 5 s (stats-update-interval × amostragem do adaptador).

Pré-requisito: cobertura gNMI da porta primária do lado s0 (série
sdn.port.bytes com device s0 + porta do s0s1 + received); retry do bring-up
se não houver (declarado). Fixture rebuild (mode 1, fluxos manuais).
Orçamento da fase: <= 10 min.

Run:  sudo ../../venv/bin/python3 E1b_locate_batching.py --run
Plot: python3 E1b_locate_batching.py --plot
Saída: output/results/E1b_batching/ + output/E1b_locate_batching.{png,pdf}
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

from _utils import ch_query
import scenario

plt = None

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "output", "results", "E1b_batching")
HOLD_S = 60
RATE_M = 20
BASELINE_S = 5
POST_S = 5
MAX_ATTEMPTS = 3
DEV_S0 = "of:0000000000000001"
TARGET_IFACE = "s0s1"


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


class Sampler(threading.Thread):
    """Amostra uma fonte a cada ~1 s com timestamp do host."""

    def __init__(self, fn, path):
        super().__init__(daemon=True)
        self.fn, self.path = fn, path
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
                    out.append((float(p[0]), int(p[1])))
                except ValueError:
                    pass
    out.sort()
    return out


GNMI_RE = re.compile(r"UPDATE\s+path=(\S+)\s+value=(\d+)\s+iface=(\S+)"
                     r"\s+target=(\S*)\s+ts=(\d+)")


def load_gnmi_stream(path, iface=TARGET_IFACE):
    out = []
    with open(path) as f:
        for line in f:
            m = GNMI_RE.search(line)
            if m and "in-octets" in m.group(1) and m.group(3) == iface \
                    and "/state/rate/" not in m.group(1):
                # ts do gNMI está em NANOSEGUNDOS
                out.append((int(m.group(5)) / 1e9, int(m.group(2))))
    out.sort()
    return out


def steps_of(series):
    """[(t_do_passo, intervalo_s, delta_bytes)] entre amostras consecutivas."""
    return [(t2, t2 - t1, v2 - v1)
            for (t1, v1), (t2, v2) in zip(series, series[1:]) if v2 > v1]


def ch_series(port, t0, t1):
    rows = ch_query(
        "SELECT toUnixTimestamp(TimeUnix) AS t, max(Value) AS v "
        "FROM otel_metrics_sum WHERE MetricName = 'sdn.port.bytes' "
        f"AND Attributes['device_id'] = '{DEV_S0}' "
        f"AND Attributes['port'] = '{port}' "
        "AND Attributes['direction'] = 'received' "
        f"AND TimeUnix >= toDateTime64({int(t0)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t1) + 2}, 9) "
        "GROUP BY t ORDER BY t")
    return [(int(r["t"]), int(float(r["v"]))) for r in rows]


def coverage_port():
    """Porta OF do s0s1 (ONOS) e se ela tem série sdn.port.bytes received."""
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


def gnmi_host_s0():
    for d in onos_get("/devices")["devices"]:
        if d["id"] == DEV_S0:
            h = d.get("mgmtAddress", "").split("://")[-1].split(":")[0]
            if h:
                return h
            break
    r = docker("inspect", "-f",
               "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", "s0")
    return r.stdout.strip() or None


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
    probe = None
    try:
        r = sh(sys.executable, "_manual_flows.py", "--install")
        print(f"[E1b] fluxos: rc={r.returncode}", flush=True)

        ofport, combos = coverage_port()
        out["ofport_s0s1"] = ofport
        out["s0_series_combos"] = combos
        covered = ofport is not None and any(
            c["p"] == str(ofport) and c["d"] == "received" for c in combos)
        print(f"[E1b] s0s1 ofport={ofport}, coberto={covered}, "
              f"combos={combos}", flush=True)
        if not covered:
            out["aborted"] = "sem cobertura gNMI de s0s1"
            return out

        # relógios de 5 s: OVS stats-update-interval e amostragem do coletor
        r = docker("exec", "s0", "ovs-vsctl", "get", "Open_vSwitch", ".",
                   "other_config:stats-update-interval", timeout=15)
        out["ovs_stats_update_interval"] = r.stdout.strip() or \
            "(não definido — default 5000 ms)"
        r = docker("exec", "collector", "python3", "-c",
                   "from collector import config; "
                   "print(config.GNMI_SAMPLE_INTERVAL_NS)", timeout=15)
        out["gnmi_sample_interval_s"] = (round(int(r.stdout.strip()) / 1e9, 1)
                                         if r.returncode == 0 else
                                         "não verificado")

        # samplers 1/s (kernel e OVSDB) + probe gNMI no device s0
        sk = Sampler(kernel_rx, os.path.join(res_dir, "kernel_s0s1.log"))
        so = Sampler(ovsdb_rx, os.path.join(res_dir, "ovsdb_s0s1.log"))
        sk.start(); so.start()
        samplers = [sk, so]
        docker("exec", "ds0", "iperf3", "-s", "-D")
        time.sleep(1)
        host = gnmi_host_s0()
        out["gnmi_probe_host"] = host
        plog = open(os.path.join(res_dir, "gnmi_stream_s0.log"), "w")
        probe = subprocess.Popen(
            ["docker", "exec", "collector", "python3", "-m",
             "collector.gnmi_client", host],
            stdout=plog, stderr=subprocess.STDOUT)
        time.sleep(BASELINE_S)

        out["t_hold_start"] = ts()
        r = docker("exec", "cl0", "iperf3", "-u", "-b", f"{RATE_M}M",
                   "-l", "1400", "-t", str(HOLD_S), "-i", "1", "-J",
                   "-c", "192.168.0.1", timeout=HOLD_S + 60)
        out["t_hold_end"] = ts()
        with open(os.path.join(res_dir, "hold_iperf.json"), "w") as f:
            f.write(r.stdout or "")
        time.sleep(POST_S)
        if probe:
            probe.terminate()
            probe = None
        plog.close()

        # ClickHouse dentro do fixture
        out["ch_series"] = ch_series(ofport, out["t_hold_start"],
                                     out["t_hold_end"])
        return out
    finally:
        for s in samplers:
            try:
                s.stop()
            except Exception as e:
                print(f"[E1b] erro ao parar sampler: {e}", flush=True)
        if probe:
            try:
                probe.terminate()
            except Exception:
                pass
        docker("exec", "cl0", "pkill", "-INT", "iperf3")
        docker("exec", "ds0", "pkill", "iperf3")
        print("[E1b] finally: samplers/probe/iperf encerrados", flush=True)


def analyze(res_dir, res):
    k = load_series(os.path.join(res_dir, "kernel_s0s1.log"))
    o = load_series(os.path.join(res_dir, "ovsdb_s0s1.log"))
    g = load_gnmi_stream(os.path.join(res_dir, "gnmi_stream_s0.log"))
    c = res["ch_series"]
    hs, he = res["t_hold_start"], res["t_hold_end"]

    def in_hold(series):
        return [(t, v) for t, v in series if hs - 2 <= t <= he + 2]

    ki, oi, gi, ci = (in_hold(x) for x in (k, o, g, c))

    # taxa do kernel no hold (referência p/ "s de tráfego")
    krate = ((ki[-1][1] - ki[0][1]) / (ki[-1][0] - ki[0][0]) / 1e6
             if len(ki) >= 2 else None)  # MB/s

    def src_summary(series, name):
        st = steps_of(series)
        return {
            "n_amostras": len(series),
            "n_passos": len(st),
            "passos_bytes": [v for _, _, v in st],
            "passos_s_de_trafego": [round(v / 1e6 / krate, 1)
                                    for _, _, v in st if krate],
            "intervalos_s": [round(i, 1) for _, i, _ in st],
            "delta_total_MB": round((series[-1][1] - series[0][1]) / 1e6, 1)
            if len(series) >= 2 else None,
        } if series else {"n_amostras": 0}

    res["fontes"] = {
        "kernel": src_summary(ki, "kernel"),
        "ovsdb": src_summary(oi, "ovsdb"),
        "gnmi_stream": src_summary(gi, "gnmi_stream"),
        "clickhouse": src_summary(ci, "clickhouse"),
    }
    res["kernel_taxa_MBps"] = round(krate, 3) if krate else None

    # conclusão suportada
    ovs_batched = len(oi) >= 2 and len(steps_of(oi)) < len(oi) - 1
    gnmi_steps = len(steps_of(gi))
    ch_steps = len(steps_of(ci))
    concl = ("não localizado (dados insuficientes)")
    if ovs_batched and gnmi_steps <= len(gi) // 3:
        concl = ("lotes JÁ nas estatísticas OVSDB (fonte): OVSDB e stream "
                 "avançam nos mesmos instantes")
    elif ovs_batched and gnmi_steps > len(gi) // 3:
        concl = ("lotes nas estatísticas OVSDB (fonte); stream gNMI idem "
                 "(herda da fonte)")
    elif not ovs_batched and gnmi_steps <= len(gi) // 3:
        concl = ("lotes surgem no ADAPTADOR (stream gNMI em passos; OVSDB "
                 "fino)")
    elif not ovs_batched and gnmi_steps > len(gi) // 3 and ch_steps <= 2:
        concl = ("lotes surgem na EXPORTAÇÃO (stream fino; ClickHouse em "
                 "passos)")
    res["conclusao"] = concl
    res["hipotese_batimento"] = (
        "se os passos forem 0/1/2 intervalos de 5 s: batimento entre os dois "
        "relógios de 5 s (ovs stats-update-interval × amostragem gNMI)")


def run_test():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== E1b: localizar os lotes do contador ===", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[E1b] tentativa {attempt}/{MAX_ATTEMPTS}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[E1b] scenario pronto: {s.num_devices} devices",
                  flush=True)
            try:
                res = run_phase(RESULTS_DIR)
            except Exception as e:
                import traceback
                res = {"aborted": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-2000:]}
                print(f"[E1b] ERRO: {res['aborted']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["attempt"] = attempt
            res["meta"]["retries_declarados"] = attempt - 1
            if res.get("aborted") and attempt < MAX_ATTEMPTS:
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[E1b] abortou ({res['aborted']}) — re-subindo",
                      flush=True)
                continue
            if not res.get("aborted"):
                analyze(RESULTS_DIR, res)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[E1b] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted"):
        print("run abortado — sem plot")
        return
    hs = s["t_hold_start"]
    k = load_series(os.path.join(RESULTS_DIR, "kernel_s0s1.log"))
    o = load_series(os.path.join(RESULTS_DIR, "ovsdb_s0s1.log"))
    g = load_gnmi_stream(os.path.join(RESULTS_DIR, "gnmi_stream_s0.log"))
    c = s["ch_series"]

    def _fig_text_overlaps(fig, name, max_print=10):
        """Imprime pares de textos cujos bboxes se sobrepõem (> 4 px²)."""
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
            leg = ax.get_legend()
            if leg:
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
    ax.plot([t - hs for t, _ in k], [v / 1e6 for _, v in k],
            label="kernel (referência)", color="#1565C0", linewidth=1.2)
    ax.plot([t - hs for t, _ in o], [v / 1e6 for _, v in o],
            label="estatísticas OVSDB", color="#E65100", marker="s",
            markersize=2.5, linewidth=1.0)
    ax.plot([t - hs for t, _ in g], [v / 1e6 for _, v in g],
            label="fluxo gNMI", color="#2E7D32", marker="o",
            markersize=2.5, linewidth=1.0)
    ax.plot([t - hs for t, _ in c], [v / 1e6 for _, v in c],
            label="ClickHouse", color="#6A1B9A", marker="^", markersize=4,
            linewidth=1.2)
    ax.axvspan(0, s["t_hold_end"] - hs, color="red", alpha=0.06,
               linewidth=0, label="hold 20 Mbit/s")
    ax.set_xlabel("tempo desde o início do hold (s)", fontsize=9)
    ax.set_ylabel("contador rx da porta (MB)", fontsize=9)
    ax.tick_params(labelsize=9)
    ax.set_title("Contador de bytes da porta em quatro pontos da cadeia "
                 "(20 Mbit/s)", fontsize=9)
    # legenda fora dos dados: canto superior esquerdo (curvas sobem à direita)
    ax.legend(fontsize=9, loc="upper left", framealpha=0.9)
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "E1b_locate_batching")
    for ext in ("png", "pdf"):
        fig.savefig(f"{base}.{ext}", dpi=300)
        print(f"Chart saved: {base}.{ext}")
    n = len(ax.lines) + len(ax.containers) + len(ax.patches) \
        + len(ax.collections)
    print(f"  [artistas] E1b: {n} plotados, {len(ax.texts)} textos")
    if n == 0:
        raise RuntimeError("E1b: axes sem artistas plotados")
    _fig_text_overlaps(fig, "E1b")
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
        print(f"[E1b] reanalisado -> {RESULTS_DIR}/summary.json")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 E1b_locate_batching.py --run | --plot")
