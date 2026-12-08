"""
E1: Acurácia da medição de vazão de porta (arquitetura Kafka direct)

Mede o erro de sdn.port.throughput e da taxa derivada de sdn.port.bytes
(deltas por tempo de evento) contra DOIS ground truths independentes:
(1) contadores de interface do kernel (/sys/class/net/<if>/statistics/,
    primário, com overhead de ~42 B/datagrama) e (2) taxa recebida do iperf3
    UDP (JSON por segundo). Tráfego cl0 -> ds0 pelas fluxos manuais
    (caminho s3:3 -> s0:3), taxas idle/5/20/50 Mbit/s (+100 só se sustentar),
    N=3 reps em ordem aleatória, hold 60 s + settle 8 s, resposta a degrau
    0->20 Mbit/s e probe gNMI durante um hold de 20 Mbit/s.

Quem computa sdn.port.throughput (leitura de código):
  - o adaptador gNMI no switch (lft counter_rate.go) mantém a janela das
    últimas 5 amostras de contador (rate-window-samples=5, default) e reporta
    rate = Δbytes/Δt entre a mais antiga e a mais recente — janela efetiva
    ≈ 4 × 5 s = ~20 s (amostras a cada 5 s: SAMPLE interval do coletor,
    collector/app/config.py:20);
  - o coletor converte bytes/s -> bits/s (×8, gnmi_translator.py:80) e grava
    o gauge sdn.port.throughput (otel.py:75). Razão esperada:
    throughput (bits/s) = 8 × taxa de deltas de bytes (bytes/s).

Isolamento: fixture `rebuild` do scenario.py (chart mutante: fluxos +
tráfego; teardown antes E depois). TODOS os dados brutos são salvos DENTRO
do bloco rebuild, antes do teardown apagar o volume do ClickHouse.
Watchdog de 20 min da fase E1; finally encerra iperf e os samplers.

Run:  sudo ../../venv/bin/python3 E1_port_throughput_accuracy.py --run
Plot: python3 E1_port_throughput_accuracy.py --plot
Saída: output/results/E1_port_accuracy/ + output/E1_port_throughput_accuracy.{png,pdf}
"""
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time

import requests

from _utils import ch_query
import scenario  # noqa: E402  (rebuild fixture; RUNBOOK.md)

plt = None  # importado só no --plot

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "output", "results", "E1_port_accuracy")
ONOS = "http://localhost:8181/onos/v1"
ONOS_AUTH = ("onos", "rocks")
CH_TABLES = {"bytes": "otel_metrics_sum", "throughput": "otel_metrics_gauge"}
CH_METRICS = {"bytes": "sdn.port.bytes", "throughput": "sdn.port.throughput"}

RATES = [0, 5, 20, 50]        # Mbit/s oferecidos (+100 só se sustentar)
EXTRA_RATE = 100
N_REPS = 3
SETTLE_S = 8
HOLD_S = 60
HOLD_S_IDLE = 40           # hold do segmento idle (janelas de 30 s cabem)
PILOT_S = 60
SUSTAIN_S = 12
WINDOWS = [5, 15, 30]      # últimos W s do hold (janela ~20 s do adaptador)
STEP_RATE = 20
UDP_OVERHEAD_B = 42           # 8 UDP + 20 IP + 14 Eth por datagrama
DATAGRAM_B = 1400            # -l 1400: sem fragmentação IP no MTU 1500
WATCHDOG_S = 20 * 60

DEV = {"s3": "of:0000000000000004", "s0": "of:0000000000000001"}
# Caminho medido pelo gNMI: s3:3 (iface s3cl0, rx de cl0) -> s0:1 (iface
# s0s1, rx vindo de s1). A porta voltada ao ds0 (s0:3/s0ds0) NAO tem serie
# gNMI (verificado no pilot v1; ver Limitações) — por isso o lado s0 usa
# s0:1/s0s1.
PORTS = {"s3": 3, "s0": 1}   # chute inicial; CORRIGIDO por descoberta no pilot
TARGET_IFACE = {"s3": "s3cl0", "s0": "s0s1"}  # nomes físicos estáveis


def sh(*args, timeout=60):
    return subprocess.run(list(args), capture_output=True, text=True,
                          timeout=timeout)


def docker(*args, timeout=60):
    return sh("docker", *args, timeout=timeout)


def onos_get(path):
    r = requests.get(f"{ONOS}{path}", auth=ONOS_AUTH, timeout=15)
    r.raise_for_status()
    return r.json()


def ts():
    return round(time.time(), 3)


# ─── samplers de contadores do kernel (1 processo longevo por container) ────

class KernelSampler(threading.Thread):
    """Thread longeva por container: 1 docker exec cat por segundo.

    Timestamp do HOST (logo antes do cat) + flush por linha — o stdout do
    docker CLI é bufferado em bloco quando não-TTY, o que atrasava o arquivo
    na versão com loop interno de shell.
    """

    def __init__(self, container: str, iface: str, path: str):
        super().__init__(daemon=True)
        self.container, self.iface = container, iface
        self._halt = threading.Event()
        self._f = open(path, "w")

    def run(self):
        base = f"/sys/class/net/{self.iface}/statistics"
        while not self._halt.is_set():
            t = time.time()
            r = docker("exec", self.container, "sh", "-c",
                       f"cat {base}/rx_bytes {base}/tx_bytes", timeout=15)
            if r.returncode == 0:
                p = r.stdout.split()
                if len(p) == 2:
                    self._f.write(f"{t:.3f} {p[0]} {p[1]}\n")
                    self._f.flush()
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


def load_kernel(path):
    """[(t, rx, tx)] do arquivo do sampler (timestamps reais do host)."""
    out = []
    with open(path) as f:
        for line in f:
            p = line.split()
            if len(p) == 3:
                try:
                    out.append((float(p[0]), int(p[1]), int(p[2])))
                except ValueError:
                    pass
    out.sort()
    return out


def kernel_interp(samples, t):
    """Valor (rx, tx, extrapolado) no instante t.

    Fora da faixa de amostras: usa a amostra da borda e sinaliza
    extrapolação (não clampa silenciosamente)."""
    if not samples:
        return None
    if t < samples[0][0]:
        return (samples[0][1], samples[0][2], True)
    if t > samples[-1][0]:
        return (samples[-1][1], samples[-1][2], True)
    for (t0, rx0, tx0), (t1, rx1, tx1) in zip(samples, samples[1:]):
        if t0 <= t <= t1:
            f = (t - t0) / (t1 - t0) if t1 > t0 else 0
            return (rx0 + f * (rx1 - rx0), tx0 + f * (tx1 - tx0), False)
    return (samples[-1][1], samples[-1][2], True)


# ─── iperf3 UDP ─────────────────────────────────────────────────────────────

def iperf_segment(rate_mbit, hold_s, out_json):
    """Roda iperf3 UDP cl0->ds0 por hold_s; salva JSON; retorna (start, end).

    Datagrama fixo de 8192 B (-l): overhead de cabeçalho conhecido
    (42 B por datagrama) para o ground truth do kernel.
    """
    t0 = ts()
    r = docker("exec", "cl0", "iperf3", "-u", "-b", f"{rate_mbit}M",
               "-l", "1400", "-t", str(hold_s), "-i", "1", "-J",
               "-c", "192.168.0.1", timeout=hold_s + 60)
    t1 = ts()
    with open(out_json, "w") as f:
        f.write(r.stdout or "")
    return t0, t1, r.returncode


def iperf_received_mbit(path):
    """Taxa RECEBIDA (Mbit/s) no lado ds0.

    Em UDP um-direcional o JSON do cliente traz em end.sum as estatísticas
    do SENDER (bytes/bps oferecidos) e o lost_percent do RECEPTOR (via
    canal de controle). Recebido = oferecido x (1 - lost%).
    """
    with open(path) as f:
        j = json.load(f)
    s = j.get("end", {}).get("sum") or {}
    bps = s.get("bits_per_second")
    lost = s.get("lost_percent")
    if bps is None:
        return None
    return bps / 1e6 * (1 - (lost or 0) / 100)


# ─── verificação de topologia e mapeamento ──────────────────────────────────

def verify_and_map():
    devices = onos_get("/devices")["devices"]
    assert len(devices) == 4, f"esperado 4 devices, obtido {len(devices)}"
    links = onos_get("/links")["links"]
    # ONOS 2.5: "state" do link é STRING (mesmo parse do coletor,
    # onos_discovery.fetch_links)
    active = [l for l in links if l.get("state") == "ACTIVE"]
    mapping = {}
    for sw, did in DEV.items():
        ports = onos_get(f"/devices/{did}/ports")["ports"]
        for p in ports:
            if (p.get("annotations") or {}).get("portName") == TARGET_IFACE[sw]:
                mapping[sw] = TARGET_IFACE[sw]
                mapping[f"{sw}_ofport"] = p.get("port")
    rows = int(ch_query("SELECT count() AS c FROM otel_metrics_gauge "
                        "WHERE MetricName = 'sdn.port.throughput'")[0]["c"])
    assert rows > 0, "sem linhas sdn.port.throughput no ClickHouse"
    return {"n_devices": len(devices), "n_links_total": len(links),
            "n_links_active": len(active), "port_rows_gauge": rows,
            "mapping": mapping}


def gnmi_host_for(device_id, container="s3"):
    """Host gNMI: mgmtAddress do ONOS; fallback: IP do container (docker
    inspect). O mgmtAddress veio VAZIO no pilot v1 — fallback necessário."""
    for d in onos_get("/devices")["devices"]:
        if d["id"] == device_id:
            h = d.get("mgmtAddress", "").split("://")[-1].split(":")[0]
            if h:
                return h
            break
    r = docker("inspect", "-f",
               "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
               container)
    return r.stdout.strip() or None


# ─── ClickHouse: séries brutas da janela ────────────────────────────────────

def ch_series(metric, device_id, port, direction, t0, t1):
    """Série por segundo (tempo de evento). Agregação declarada: bytes
    (counter cumulativo) = MÁXIMO por segundo (valor mais recente);
    throughput (gauge) = MÉDIA das amostras do segundo."""
    table = CH_TABLES["throughput" if metric == "throughput" else "bytes"]
    rows = ch_query(
        f"SELECT toUnixTimestamp(TimeUnix) AS t, Value AS v "
        f"FROM {table} WHERE MetricName = '{CH_METRICS[metric]}' "
        f"AND Attributes['device_id'] = '{device_id}' "
        f"AND Attributes['port'] = '{port}' "
        f"AND Attributes['direction'] = '{direction}' "
        f"AND TimeUnix >= toDateTime64({int(t0)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t1) + 2}, 9) "
        f"ORDER BY t")
    agg = {}
    for r in rows:
        t, v = int(r["t"]), float(r["v"])
        if metric == "bytes":
            agg[t] = max(agg.get(t, v), v)
        else:
            agg.setdefault(t, []).append(v)
    if metric == "bytes":
        return sorted(agg.items())
    return sorted((t, sum(vs) / len(vs)) for t, vs in agg.items())


# ─── watchdog ───────────────────────────────────────────────────────────────

class Watchdog:
    def __init__(self, budget_s):
        self.deadline = time.time() + budget_s
        self.expired = False
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        while time.time() < self.deadline:
            time.sleep(5)
            if self.expired:
                return
        self.expired = True

    def check(self, where):
        if self.expired:
            raise TimeoutError(f"watchdog E1 ({WATCHDOG_S}s) em {where}")


# ─── fase experimental (dentro do rebuild) ──────────────────────────────────

def run_phase(res_dir, pilot_only=False):
    wd = Watchdog(WATCHDOG_S)
    timeline = {"t_phase0": ts()}
    samplers = []
    gnmi_probe = None
    iperf_client_log = open(os.path.join(res_dir, "gnmi_probe.log"), "w")
    try:
        # fluxos manuais (caminho s3:3 -> s0:3); IDs gravados pelo próprio
        # _manual_flows.py em output/results/07_outage/manual_flows.json
        r = sh(sys.executable, "_manual_flows.py", "--install")
        print(f"[E1] fluxos manuais: rc={r.returncode} {r.stdout[-200:]}",
              flush=True)
        shutil.copy(os.path.join(os.path.dirname(res_dir), "07_outage",
                                 "manual_flows.json"),
                    os.path.join(res_dir, "manual_flows.json"))

        info = verify_and_map()
        json.dump(info, open(os.path.join(res_dir, "topology.json"), "w"),
                  indent=2)
        print(f"[E1] topologia: {info}", flush=True)
        iface_s3 = info["mapping"].get("s3")
        iface_s0 = info["mapping"].get("s0")
        assert iface_s3 and iface_s0, f"mapeamento de portas falhou: {info}"

        # ── diagnóstico read-only (antes do tráfego), salvo em diagnosis/ ──
        diag = os.path.join(res_dir, "diagnosis")
        os.makedirs(diag, exist_ok=True)
        for sw in ("s0", "s1", "s2", "s3"):
            r = docker("exec", sw, "ovs-vsctl", "--columns=name,ofport",
                       "list", "Interface", timeout=30)
            with open(os.path.join(diag, f"ovs_vsctl_{sw}.txt"), "w") as f:
                f.write(r.stdout or r.stderr)
        for did in ("of:0000000000000001", "of:0000000000000002",
                    "of:0000000000000003", "of:0000000000000004"):
            with open(os.path.join(
                    diag, f"onos_ports_{did[-1]}.json"), "w") as f:
                json.dump(onos_get(f"/devices/{did}/ports"), f, indent=2)
        r = docker("logs", "collector", "--tail", "300", timeout=30)
        with open(os.path.join(diag, "collector_log_tail.txt"), "w") as f:
            f.write(r.stdout or "")
        dhost = gnmi_host_for(DEV["s3"])
        with open(os.path.join(diag, "gnmi_probe_diag.log"), "w") as df:
            dp = subprocess.Popen(
                ["docker", "exec", "collector", "python3", "-m",
                 "collector.gnmi_client", dhost],
                stdout=df, stderr=subprocess.STDOUT)
            time.sleep(10)
            dp.terminate()
        print(f"[E1] diagnóstico salvo em {diag} (probe host {dhost})",
              flush=True)

        # samplers do kernel (1 thread longeva por container, INICIADA)
        for ctr, ifc, fn in (("s3", iface_s3, "kernel_s3.log"),
                             ("s0", iface_s0, "kernel_s0.log")):
            k = KernelSampler(ctr, ifc, os.path.join(res_dir, fn))
            k.start()
            samplers.append(k)
        docker("exec", "ds0", "iperf3", "-s", "-D")
        time.sleep(2)

        # ── PILOT v2: 20 Mbit/s por 60 s; +5 s de amostra após o hold ──
        print("[E1] PILOT: 20 Mbit/s por 60 s", flush=True)
        p0, p1, rc = iperf_segment(20, PILOT_S,
                                   os.path.join(res_dir, "pilot_iperf.json"))
        time.sleep(5)  # samplers cobrem o fim da janela
        pilot = {"t_start": p0, "t_end": p1, "rc": rc}
        rcvd = iperf_received_mbit(os.path.join(res_dir, "pilot_iperf.json"))
        pilot["iperf_received_mbit"] = rcvd
        k3 = load_kernel(os.path.join(res_dir, "kernel_s3.log"))
        k0 = load_kernel(os.path.join(res_dir, "kernel_s0.log"))
        dt = p1 - p0
        a3, b3k = kernel_interp(k3, p0), kernel_interp(k3, p1)
        a0, b0k = kernel_interp(k0, p0), kernel_interp(k0, p1)
        pilot["kernel_extrapolated"] = bool(a3[2] or b3k[2] or a0[2] or b0k[2])
        pilot["kernel_s3_rx_MBps"] = (b3k[0] - a3[0]) / dt / 1e6
        pilot["kernel_s0_rx_MBps"] = (b0k[0] - a0[0]) / dt / 1e6
        # descoberta orientada a DADOS: a numeração de portas OF muda entre
        # bring-ups (v1: s3cl0=3; v2: series em outros números). Inventario
        # de series na janela e escolha pelo maior delta de bytes (rx).
        inv = ch_query(
            "SELECT Attributes['device_id'] AS d, Attributes['port'] AS p, "
            "Attributes['direction'] AS dir, count() AS c, "
            "max(Value) - min(Value) AS delta "
            "FROM otel_metrics_sum WHERE MetricName = 'sdn.port.bytes' "
            f"AND TimeUnix >= toDateTime64({int(p0)}, 9) "
            f"AND TimeUnix < toDateTime64({int(p1) + 2}, 9) "
            "GROUP BY d, p, dir ORDER BY delta DESC")
        json.dump(inv, open(os.path.join(res_dir,
                                         "series_inventory.json"), "w"),
                  indent=2, default=str)
        pilot["series_inventory_n"] = len(inv)
        # PRIMÁRIA DINÂMICA: a cobertura de portas muda a cada bring-up
        # (3 padrões em 3 subidas). Entre as séries received de s3 e s0,
        # primária = maior delta de bytes (a iface física correspondente
        # tem kernel sampler: s3cl0 rx / s0s1 rx).
        primary = None
        for sw in ("s3", "s0"):
            cand = [r for r in inv
                    if r["d"] == DEV[sw] and r["dir"] == "received"]
            if cand:
                best = max(cand, key=lambda r: float(r["delta"]))
                pilot[f"chosen_port_{sw}"] = {
                    "port": best["p"],
                    "delta_MB": round(float(best["delta"]) / 1e6, 2)}
                if primary is None or float(best["delta"]) > primary[2]:
                    primary = (sw, int(best["p"]), float(best["delta"]))
        if primary:
            pilot["primary"] = {
                "sw": primary[0], "port": primary[1],
                "kernel_log": f"kernel_{primary[0]}.log",
                "iface": TARGET_IFACE[primary[0]],
                "delta_MB": round(primary[2] / 1e6, 2)}
            PORTS[primary[0]] = primary[1]
        print(f"[E1] primária dinâmica: {pilot.get('primary')}", flush=True)
        if not primary:
            pilot["verdict"] = "FAIL (nenhuma série received com tráfego)"
            json.dump(pilot, open(os.path.join(res_dir, "pilot.json"), "w"),
                      indent=2)
            print("[E1] PILOT FALHOU — sem série primária; dados salvos",
                  flush=True)
            return {"pilot": pilot, "aborted": True}
        psw = pilot["primary"]["sw"]
        thr0 = ch_series("throughput", DEV[psw], PORTS[psw], "received",
                         p0, p1)
        byt0 = ch_series("bytes", DEV[psw], PORTS[psw], "received", p0, p1)
        kP = load_kernel(os.path.join(res_dir,
                                      pilot["primary"]["kernel_log"]))
        # cobertura do outro lado (rows contados, sem critério)
        osw = "s0" if psw == "s3" else "s3"
        thr = ch_series("throughput", DEV[osw], PORTS[osw], "received",
                        p0, p1)
        byt = ch_series("bytes", DEV[osw], PORTS[osw], "received", p0, p1)
        pilot["n_rows_coverage_side"] = {"sw": osw,
                                         "bytes": len(byt),
                                         "throughput": len(thr)}
        pilot["n_throughput_rows_primary"] = len(thr0)
        pilot["n_bytes_rows_primary"] = len(byt0)
        # PRIMÁRIA = s0:1 (s0s1 rx). Passos do contador durante o hold:
        stepsP = [(tb - p0, vb - va, tb - ta)
                  for (ta, va), (tb, vb) in zip(byt0, byt0[1:]) if vb > va]
        pilot["bytes_steps_primary"] = {"n": len(stepsP),
                                        "sizes_MB": [round(s[1] / 1e6, 2)
                                                     for s in stepsP],
                                        "intervals_s": [s[2] for s in stepsP]}
        # cumulativo do hold inteiro: delta CH vs kernel (MB e %)
        ch_cum = (byt0[-1][1] - byt0[0][1]) if len(byt0) >= 2 else None
        kern_cum = (kernel_interp(kP, byt0[0][0])[0]
                    if byt0 else None)
        kern_cum = (kernel_interp(kP, byt0[-1][0])[0] - kern_cum) \
            if ch_cum is not None and kern_cum is not None else None
        pilot["hold_cumulative_primary"] = {
            "ch_delta_MB": round(ch_cum / 1e6, 2) if ch_cum else None,
            "kernel_delta_MB": round(kern_cum / 1e6, 2)
            if kern_cum else None,
            "ch_vs_kernel_pct": round(100 * ch_cum / kern_cum, 1)
            if ch_cum and kern_cum else None,
            "ch_first_last_t_rel": [round(byt0[0][0] - p0, 1),
                                    round(byt0[-1][0] - p0, 1)]
            if len(byt0) >= 2 else None}
        # últimos 15 s: razão de unidades e throughput vs 20 Mbit/s
        w0 = p1 - 15
        thr15 = [v for tt, v in thr0 if tt >= w0]
        byt15 = [(tt, v) for tt, v in byt0 if tt >= w0]
        pilot["last15"] = {
            "throughput_mean_Mbit": (sum(thr15) / len(thr15) / 1e6)
            if thr15 else None,
            "bytes_rate_x8_Mbit": ((byt15[-1][1] - byt15[0][1]) *
                                   8 / (byt15[-1][0] - byt15[0][0]) / 1e6)
            if len(byt15) >= 2 else None}
        if pilot["last15"]["throughput_mean_Mbit"] and \
                pilot["last15"]["bytes_rate_x8_Mbit"]:
            pilot["last15"]["unit_ratio"] = (
                pilot["last15"]["throughput_mean_Mbit"] /
                pilot["last15"]["bytes_rate_x8_Mbit"])
        # razão kernel/iperf (overhead medido) no hold, lado s0
        try:
            pj = json.load(open(os.path.join(res_dir, "pilot_iperf.json")))
            iperf_bytes = float((pj.get("end", {}).get("sum_received")
                                 or {}).get("bytes") or 0)
        except Exception:
            iperf_bytes = 0
        if iperf_bytes and kern_cum:
            pilot["overhead_ratio_kernel_iperf"] = round(kern_cum / iperf_bytes, 4)
        # (b) inspeção ao vivo das chaves de Attributes + 3 rows de amostra
        insp = {}
        for metric, table in (("sdn.port.bytes", "otel_metrics_sum"),
                              ("sdn.port.throughput", "otel_metrics_gauge")):
            insp[metric] = {
                "mapKeys": ch_query(
                    f"SELECT DISTINCT mapKeys(Attributes) AS k, count() AS c "
                    f"FROM {table} WHERE MetricName = '{metric}' "
                    f"GROUP BY k ORDER BY c DESC"),
                "sample_rows": ch_query(
                    f"SELECT TimeUnix, Value, Attributes "
                    f"FROM {table} WHERE MetricName = '{metric}' "
                    f"ORDER BY TimeUnix DESC LIMIT 3"),
            }
        json.dump(insp, open(os.path.join(res_dir,
                                          "attributes_inspection.json"), "w"),
                  indent=2, default=str)
        # MTU do veth (sem fragmentação IP com datagrama 1400)
        r = docker("exec", "s3", "cat", f"/sys/class/net/{iface_s3}/mtu")
        pilot["mtu_s3cl0"] = r.stdout.strip()
        pilot["datagram_bytes"] = DATAGRAM_B
        # (f) teste do probe gNMI por 5 s
        phost = gnmi_host_for(DEV["s3"])
        pilot["gnmi_probe_host"] = phost
        plog = os.path.join(res_dir, "gnmi_probe_test.log")
        with open(plog, "w") as pf:
            pr = subprocess.Popen(
                ["docker", "exec", "collector", "python3", "-m",
                 "collector.gnmi_client", phost],
                stdout=pf, stderr=subprocess.STDOUT)
            time.sleep(5)
            pr.terminate()
        pilot["gnmi_probe_works"] = "UPDATE" in open(plog).read()
        if thr and byt and len(byt) >= 2:
            # cobertura s3 (secundária): razão de unidades na série s3
            bps = sum(v for _, v in thr) / len(thr)
            brate = (byt[-1][1] - byt[0][1]) / (byt[-1][0] - byt[0][0]) * 8
            pilot["unit_ratio_s3_coverage"] = bps / brate if brate else None
        json.dump(pilot, open(os.path.join(res_dir, "pilot.json"), "w"),
                  indent=2)
        print(f"[E1] pilot: {pilot}", flush=True)
        exp20 = 20 * (1 + UDP_OVERHEAD_B / DATAGRAM_B) / 8
        pilot["expected_kernel_MBps"] = exp20
        ok = (rcvd is not None and rcvd > 15 and
              (pilot.get("kernel_s3_rx_MBps") or 0) > 0.8 * exp20 and
              (pilot.get("kernel_s0_rx_MBps") or 0) > 0.8 * exp20 and
              pilot.get("n_bytes_rows_primary", 0) >= 2 and
              (pilot.get("primary", {}).get("delta_MB") or 0) > 10)
        if pilot_only and ok:
            pilot["verdict"] = "PASS"
            json.dump(pilot, open(os.path.join(res_dir, "pilot.json"),
                                  "w"), indent=2)
            print("[E1] PILOT PASS (modo pilot-only) — parando", flush=True)
            return {"pilot": pilot, "aborted": False, "pilot_only": True,
                    "topology": info}
        if not ok:
            pilot["verdict"] = "FAIL"
            json.dump(pilot, open(os.path.join(res_dir, "pilot.json"), "w"),
                      indent=2)
            print("[E1] PILOT FALHOU — parando (dados salvos; teardown pelo "
                  "fixture)", flush=True)
            return {"pilot": pilot, "aborted": True}

        # ── sustain check: inclui 100 Mbit/s só se sustentar ──
        rates = list(RATES)
        sus = {}
        for rate in ([20] + [EXTRA_RATE]):
            t0 = ts()
            _, _, rc = iperf_segment(rate, SUSTAIN_S,
                                     os.path.join(res_dir, f"sustain_{rate}.json"))
            r_m = iperf_received_mbit(
                os.path.join(res_dir, f"sustain_{rate}.json"))
            sus[rate] = r_m
            wd.check("sustain")
        if sus.get(EXTRA_RATE) and sus[EXTRA_RATE] > 0.8 * EXTRA_RATE:
            rates.append(EXTRA_RATE)
        timeline["sustain_received_mbit"] = sus
        print(f"[E1] sustain: {sus} -> taxas {rates}", flush=True)

        # ── plano de reps por taxa: N=3 para 0/5/20; 50 e 100 cortados
        # para N=2 pelo teto de 20 min (condição g; 100 sustentou no
        # pré-check — corte declarado por orçamento, não por sustentação) ──
        reps_for = {r: (N_REPS if r in (0, 5, 20) else 2) for r in rates}
        cut_50 = reps_for.get(50, 3) < N_REPS
        cut_100 = reps_for.get(100, 3) < N_REPS
        print(f"[E1] plano de reps: {reps_for}", flush=True)

        segments = []
        rng = random.Random(20261102)
        for rep in range(1, N_REPS + 1):
            order = [r for r in rates if rep <= reps_for[r]]
            rng.shuffle(order)
            for rate in order:
                wd.check(f"rep {rep} rate {rate}")
                seg = {"rep": rep, "rate_mbit": rate,
                       "t_settle": ts()}
                time.sleep(SETTLE_S)
                seg["t_hold_start"] = ts()
                if rate > 0:
                    f_json = os.path.join(res_dir, f"iperf_r{rep}_{rate}.json")
                    _, seg["t_hold_end"], seg["rc"] = iperf_segment(
                        rate, HOLD_S, f_json)
                    seg["iperf_json"] = os.path.basename(f_json)
                else:
                    time.sleep(HOLD_S_IDLE)
                    seg["t_hold_end"] = ts()
                    seg["rc"] = 0
                # probe gNMI durante UM hold de 20 Mbit/s (rep 1)
                if rep == 1 and rate == 20 and gnmi_probe is None:
                    host = gnmi_host_for(DEV["s3"])
                    seg["gnmi_probe_host"] = host
                    gnmi_probe = subprocess.Popen(
                        ["docker", "exec", "collector", "python3", "-m",
                         "collector.gnmi_client", host],
                        stdout=iperf_client_log, stderr=subprocess.STDOUT)
                    seg["t_gnmi_probe"] = ts()
                    time.sleep(25)
                    gnmi_probe.terminate()
                    gnmi_probe = None
                time.sleep(5)  # samplers cobrem o fim do hold
                # inventário de cobertura deste hold (8 séries, delta)
                seg["series_inventory"] = ch_query(
                    "SELECT Attributes['device_id'] AS d, "
                    "Attributes['port'] AS p, Attributes['direction'] AS dir, "
                    "count() AS c, max(Value) - min(Value) AS delta "
                    "FROM otel_metrics_sum WHERE MetricName = 'sdn.port.bytes' "
                    f"AND TimeUnix >= toDateTime64({int(seg['t_hold_start'])}, 9) "
                    f"AND TimeUnix < toDateTime64({int(seg['t_hold_end']) + 2}, 9) "
                    "GROUP BY d, p, dir ORDER BY delta DESC")
                segments.append(seg)
                print(f"[E1] rep {rep} rate {rate}M done "
                      f"({seg['t_hold_end'] - seg['t_settle']:.0f}s)", flush=True)
        timeline["segments"] = segments
        timeline["cut_50_to_N2"] = cut_50
        timeline["cut_100_to_N2"] = cut_100
        # estado em disco ANTES da coleta: mesmo com crash depois, os
        # limites dos holds e a primária estão preservados
        json.dump({"timeline": timeline, "pilot": pilot},
                  open(os.path.join(res_dir, "run_state.json"), "w"),
                  indent=2, default=str)

        # ── coleta ClickHouse dos segmentos ANTES do degrau (resiliência:
        # se o watchdog estourar no degrau, os dados dos holds estão salvos) ──
        def collect_raw(t0w, t1w):
            raw = {}
            for sw, did in DEV.items():
                for metric in ("bytes", "throughput"):
                    for d in ("received", "sent"):
                        raw[f"{sw}_{metric}_{d}"] = ch_series(
                            metric, did, PORTS[sw], d, t0w, t1w)
            return raw

        t0w = timeline["t_phase0"]
        raw = collect_raw(t0w, ts())
        json.dump(raw, open(os.path.join(res_dir,
                                         "clickhouse_series.json"), "w"))
        print(f"[E1] series CH (segmentos): "
              f"{ {k: len(v) for k, v in raw.items()} }", flush=True)

        # ── resposta a degrau 0 -> 20 Mbit/s (guardada por orçamento) ──
        if wd.deadline - time.time() < 30 + HOLD_S + 15:
            timeline["step"] = None
            print("[E1] degrau PULADO: orçamento insuficiente", flush=True)
        else:
            time.sleep(30)  # idle >= 30 s (janela ~20 s do adaptador)
            t_step = ts()
            _, _, rc = iperf_segment(STEP_RATE, HOLD_S,
                                     os.path.join(res_dir, "step_iperf.json"))
            time.sleep(5)  # samplers cobrem o fim do degrau
            timeline["step"] = {"t_step_cmd": t_step, "rc": rc,
                                "t_end": ts()}
            print(f"[E1] degrau 0->20M registrado em {t_step}", flush=True)
            # recoleta da janela completa (inclui o degrau)
            raw = collect_raw(t0w, ts())
            json.dump(raw, open(os.path.join(
                res_dir, "clickhouse_series.json"), "w"))
        timeline["t_window"] = [t0w, ts()]
        timeline["raw_rows"] = {k: len(v) for k, v in raw.items()}
        print(f"[E1] series ClickHouse: {timeline['raw_rows']}", flush=True)
        timeline["primary"] = pilot.get("primary")
        return {"pilot": pilot, "aborted": False, "timeline": timeline,
                "topology": info}
    finally:
        for s in samplers:
            try:
                s.stop()
            except Exception as e:
                print(f"[E1] erro ao parar sampler: {e}", flush=True)
        if gnmi_probe:
            try:
                gnmi_probe.terminate()
            except Exception:
                pass
        for args in (("exec", "cl0", "pkill", "-INT", "iperf3"),
                     ("exec", "ds0", "pkill", "iperf3")):
            try:
                docker(*args)
            except Exception:
                pass
        try:
            iperf_client_log.close()
        except Exception:
            pass
        print("[E1] finally: samplers e iperf encerrados", flush=True)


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


def run_test(pilot_only=False):
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== E1: acurácia da vazão de porta (Kafka direct) ===", flush=True)
    # A cobertura de interfaces do adaptador gNMI é racy por bring-up
    # (diagnóstico: adaptador reporta só parte das ifaces OVSDB; causa
    # exata não verificada ao vivo). Prática do projeto p/ races do LFT:
    # retentar a subida. Retry SÓ quando o pilot aborta (barato); erros
    # de watchdog/outras exceções param e reportam.
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        print(f"[E1] tentativa {attempt}/{max_attempts}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[E1] scenario pronto: {s.num_devices} devices",
                  flush=True)
            try:
                res = run_phase(RESULTS_DIR, pilot_only)
            except Exception as e:
                import traceback
                res = {"aborted": True, "pilot_only": pilot_only,
                       "error": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-3000:]}
                print(f"[E1] ERRO capturado: {res['error']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["scenario"] = {"lft_mode": "1", "soak_s": 60}
            res["meta"]["attempt"] = attempt
            pilot_fail = (res.get("aborted")
                          and not res.get("error")
                          and attempt < max_attempts)
            if pilot_fail:
                # preserva evidência da tentativa falha antes de re-subir
                for fn in ("pilot.json", "series_inventory.json"):
                    src = os.path.join(RESULTS_DIR, fn)
                    if os.path.exists(src):
                        shutil.copy(src, os.path.join(
                            RESULTS_DIR, f"fail_attempt{attempt}_{fn}"))
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[E1] pilot abortou (tentativa {attempt}) — "
                      f"re-subindo a pilha", flush=True)
                continue
            if not res.get("aborted") and not res.get("pilot_only"):
                try:
                    summarize(RESULTS_DIR, res)
                except Exception as e:
                    import traceback
                    res["summarize_error"] = f"{type(e).__name__}: {e}"
                    res["summarize_traceback"] = traceback.format_exc()[-2000:]
                    print(f"[E1] erro no summarize: {e}", flush=True)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[E1] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


# ─── pós-processamento (erros por janela, degrau, quantização) ──────────────

def summarize(res_dir, res):
    """Pós-processamento. PRIMÁRIA = s0:1 (s0s1 rx) vs kernel s0s1 rx."""
    tl = res["timeline"]
    k3 = load_kernel(os.path.join(res_dir, "kernel_s3.log"))
    k0 = load_kernel(os.path.join(res_dir, "kernel_s0.log"))
    raw = json.load(open(os.path.join(res_dir, "clickhouse_series.json")))
    pri = (tl.get("primary") or res.get("pilot", {}).get("primary")
           or {"sw": "s0", "kernel_log": "kernel_s0.log"})
    kP = load_kernel(os.path.join(res_dir, pri["kernel_log"]))

    def ch_dict(key):
        return {t: v for t, v in raw[key]}

    bP = ch_dict(f"{pri['sw']}_bytes_received")
    tP = ch_dict(f"{pri['sw']}_throughput_received")

    def window_stats(seg, W):
        """(kernel_MBps, bytes_rate_MBps, thr_Mbit, extrap) nos últimos W s."""
        he = seg["t_hold_end"]
        ws, we = he - W, he
        ka, kb = kernel_interp(kP, ws), kernel_interp(kP, we)
        kern = ((kb[0] - ka[0]) / W / 1e6) if ka and kb else None
        kextrap = bool(ka[2] or kb[2]) if ka and kb else None
        bs = [v for tt, v in sorted(bP.items()) if ws <= tt < we]
        bts = [tt for tt in sorted(bP) if ws <= tt < we]
        brate = ((bs[-1] - bs[0]) / (bts[-1] - bts[0]) / 1e6
                 if len(bs) >= 2 else None)
        ths = [v for tt, v in sorted(tP.items()) if ws <= tt < we]
        thr = (sum(ths) / len(ths) / 1e6) if ths else None
        return kern, brate, thr, kextrap

    per_rate = {}
    for seg in tl["segments"]:
        rate = seg["rate_mbit"]
        row = {"rep": seg["rep"]}
        for W in WINDOWS:
            kern, brate, thr, kextrap = window_stats(seg, W)
            row[f"W{W}"] = {"kernel_MBps": kern,
                            "kernel_extrapolated": kextrap,
                            "bytes_rate_MBps": brate,
                            "throughput_Mbit": thr}
        # cumulativo do hold inteiro (s0): CH vs kernel
        hs, he = seg["t_hold_start"], seg["t_hold_end"]
        bs = sorted((tt, v) for tt, v in bP.items() if hs <= tt < he)
        ch_delta = (bs[-1][1] - bs[0][1]) if len(bs) >= 2 else None
        ki0, ki1 = kernel_interp(kP, bs[0][0]), kernel_interp(kP, bs[-1][0])
        kd = (ki1[0] - ki0[0]) if ki0 and ki1 else None
        row["hold_cumulative"] = {
            "ch_delta_bytes": ch_delta,
            "kernel_delta_bytes": kd,
            "kernel_extrapolated": bool(ki0[2] or ki1[2])
            if ki0 and ki1 else None,
            "ch_vs_kernel_pct": round(100 * ch_delta / kd, 1)
            if ch_delta and kd else None,
            "ch_first_last_t": [bs[0][0], bs[-1][0]] if len(bs) >= 2 else None}
        # razão kernel/iperf (overhead medido) por hold — janela = hold inteiro
        if seg.get("iperf_json"):
            try:
                pj = json.load(open(os.path.join(res_dir, seg["iperf_json"])))
                iperf_bytes = float((pj.get("end", {}).get("sum_received")
                                     or {}).get("bytes") or 0)
            except Exception:
                iperf_bytes = 0
            if iperf_bytes and kd:
                row["overhead_ratio_kernel_iperf"] = round(kd / iperf_bytes, 4)
        # razão de unidades em regime (últimos 15 s)
        u = row.get("W15", {})
        if u.get("throughput_Mbit") and u.get("bytes_rate_MBps"):
            row["unit_ratio_last15"] = round(
                u["throughput_Mbit"] / (8 * u["bytes_rate_MBps"]), 4)
        per_rate.setdefault(rate, []).append(row)
    res["per_rate"] = per_rate

    # (f) bytes entre timestamps de evento consecutivos vs kernel (s0, rx)
    diffs, steps = [], []
    series = sorted((tt, v) for tt, v in raw[f"{pri['sw']}_bytes_received"])
    for (ta, va), (tb, vb) in zip(series, series[1:]):
        if vb > va:
            steps.append((tb, vb - va))
            ka, kb = kernel_interp(kP, ta), kernel_interp(kP, tb)
            if ka and kb:
                kd = kb[0] - ka[0]
                if kd > 0:
                    diffs.append(((vb - va) - kd, (vb - va) / kd))
    res["event_vs_kernel"] = {
        "n_steps": len(steps),
        "steps_bytes": sorted(v for _, v in steps),
        "rel_diff_median": sorted(d[1] for d in diffs)[len(diffs) // 2]
        if diffs else None}

    # resposta a degrau (pode ter sido pulada por orçamento)
    st = tl.get("step")
    res["step_skipped"] = st is None
    res["step_response"] = None
    if st is not None:
        t_step = st["t_step_cmd"]
        steady = [v for tt, v in sorted(tP.items())
                  if t_step + 30 <= tt <= t_step + HOLD_S]
        steady_mean = sum(steady) / len(steady) / 1e6 if steady else None
        ks = [rx for tt, rx, _ in kP
              if t_step + HOLD_S - 30 <= tt <= t_step + HOLD_S]
        k_steady = ((ks[-1] - ks[0]) / 30 / 1e6) if len(ks) >= 2 else None
        k_reach, thr_reach = None, None
        if steady_mean:
            for tt, v in sorted(tP.items()):
                if tt >= t_step and v / 1e6 >= 0.9 * steady_mean:
                    thr_reach = tt - t_step
                    break
        if k_steady:
            for tt, rx, _ in kP:
                if tt >= t_step:
                    a, b_ = kernel_interp(kP, tt), kernel_interp(kP, tt + 5)
                    if a and b_ and (b_[0] - a[0]) / 5 / 1e6 >= 0.9 * k_steady:
                        k_reach = tt - t_step
                        break
        res["step_response"] = {"steady_throughput_Mbit": steady_mean,
                                "kernel_steady_MBps": k_steady,
                                "kernel_90p_s": k_reach,
                                "throughput_90p_s": thr_reach}

    # quantização por taxa: passos do contador (s0) por hold
    qz = {}
    for seg in tl["segments"]:
        rate = seg["rate_mbit"]
        hs, he = seg["t_hold_start"], seg["t_hold_end"]
        ss = sorted((tt, v) for tt, v in bP.items() if hs <= tt < he)
        d = [vb - va for (ta, va), (tb, vb) in zip(ss, ss[1:]) if vb > va]
        qz.setdefault(rate, []).extend(d)
    res["quantization"] = {
        rate: {"steps": sorted(d), "bound_bytes": rate * 5 / 8 * 1e6}
        for rate, d in qz.items()}
    res["cut_50_to_N2"] = tl.get("cut_50_to_N2", False)


# ─── plot ───────────────────────────────────────────────────────────────────

def _fig_text_check(fig, name, max_print=15):
    """Verificação FORTE: sobreposição par-a-par (> 4 px²) e artistas de
    texto fora da área da figura (títulos, eixos, ticks EM VISTA, legendas,
    anotações). FALHA se houver qualquer problema."""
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
            b1, b2 = items[i][1], items[j][1]
            if b1.overlaps(b2):
                w = min(b1.x1, b2.x1) - max(b1.x0, b2.x0)
                h = min(b1.y1, b2.y1) - max(b1.y0, b2.y0)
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


def _save_panel(plt, draw, base, letter):
    """Figura individual 6,3x3,6 (formato de figura): sem título, fontes >= 9 pt,
    legenda ABAIXO dos eixos (fig.legend), rótulo de canto, checagens."""
    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    draw(ax)
    ax.set_title("")
    ax.tick_params(labelsize=9)
    for lbl in (ax.xaxis.label, ax.yaxis.label):
        if lbl.get_text():
            lbl.set_fontsize(9)
    for a in ax.texts:
        a.set_fontsize(max(9, a.get_fontsize()))
    handles, labels_ = [], []
    for a in fig.axes:  # inclui eixos gêmeos
        h_, l_ = a.get_legend_handles_labels()
        handles += h_
        labels_ += l_
    seen, hh, ll = set(), [], []
    for h, l in zip(handles, labels_):
        if l and l not in seen:
            seen.add(l)
            hh.append(h)
            ll.append(l)
    if hh:
        max_len = max(len(l) for l in ll)
        ncols = 1 if max_len > 18 else (3 if len(hh) <= 3 else 2)
        fig.legend(hh, ll, loc="outside lower center", ncols=ncols,
                   fontsize=9, frameon=False)
    # rótulo de canto FORA da região de dados (acima dos eixos)
    ax.text(0.0, 1.02, f"({letter})", transform=ax.transAxes,
            fontsize=9, va="bottom", ha="left")
    for ext in ("png", "pdf"):
        path = f"{base}_{letter}.{ext}"
        fig.savefig(path, dpi=300)
        print(f"Panel saved: {path}")
    for a in fig.axes:
        n = len(a.lines) + len(a.containers) + len(a.patches) \
            + len(a.collections)
        print(f"  [artistas] {os.path.basename(base)}_{letter}: "
              f"{n} plotados")
        if n == 0:
            raise RuntimeError(f"{base}_{letter}: axes sem artistas")
    _fig_text_check(fig, f"{os.path.basename(base)}_{letter}")
    plt.close(fig)


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted") or s.get("pilot_only") or "per_rate" not in s:
        print("run abortado ou pilot-only — sem plot")
        return
    tl = s["timeline"]
    pri = tl.get("primary") or {"sw": "s0", "kernel_log": "kernel_s0.log"}
    psw = pri["sw"]
    raw = json.load(open(os.path.join(RESULTS_DIR,
                                      "clickhouse_series.json")))
    kP = load_kernel(os.path.join(RESULTS_DIR,
                                  pri.get("kernel_log", "kernel_s0.log")))
    per_rate = s["per_rate"]
    KERNEL, GNMI, CH = "#1565C0", "#2E7D32", "#6A1B9A"
    wcolors = {5: "#1565C0", 15: "#2E7D32", 30: "#E65100"}
    segs = {f"r{g['rep']}_{g['rate_mbit']}": g for g in tl["segments"]}
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "E1_port_throughput_accuracy")

    def _rcv(rate, rep):
        g = segs.get(f"r{rep}_{rate}")
        if g and g.get("iperf_json"):
            try:
                j = json.load(open(os.path.join(RESULTS_DIR,
                                                g["iperf_json"])))
                sm = j["end"]["sum"]
                return sm["bits_per_second"] / 1e6 * \
                    (1 - (sm.get("lost_percent") or 0) / 100)
            except Exception:
                pass
        return None

    # ── (a) erro relativo vs kernel por rep: pontos por janela + cumulativo ──
    def draw_a(ax):
        labeled_w, labeled_cum = set(), False
        for rate, rows in per_rate.items():
            ri = int(rate)
            for r in rows:
                x = _rcv(rate, r["rep"]) or ri
                for W in WINDOWS:
                    u = r[f"W{W}"]
                    if u["throughput_Mbit"] and u["kernel_MBps"] and ri > 0:
                        exp = u["kernel_MBps"] * 8
                        ax.plot(x, (u["throughput_Mbit"] - exp) / exp * 100,
                                marker="o", markersize=5,
                                linestyle="None", color=wcolors[W],
                                label=(f"janela {W} s"
                                       if W not in labeled_w else None))
                        labeled_w.add(W)
                cum = r["hold_cumulative"]
                if cum["ch_delta_bytes"] and cum["kernel_delta_bytes"] \
                        and ri > 0:
                    ax.plot(x, (cum["ch_delta_bytes"] -
                                cum["kernel_delta_bytes"]) /
                            cum["kernel_delta_bytes"] * 100,
                            marker="s", markersize=6, linestyle="None",
                            color=CH,
                            label=("cumulativo do hold"
                                   if not labeled_cum else None))
                    labeled_cum = True
        ax.axhline(0, color="gray", linewidth=0.8)
        ax.set_xlabel("taxa recebida real (Mbit/s)")
        ax.set_ylabel("erro relativo vs kernel (%)")

    # ── (b) hold de 20 Mbit/s rep 1: kernel + stems ──
    seg20 = next(g for g in tl["segments"]
                 if g["rate_mbit"] == 20 and g["rep"] == 1)
    hs, he = seg20["t_hold_start"], seg20["t_hold_end"]

    def draw_b(ax):
        kpts = [((t2 - hs), (rx2 - rx1) * 8 / (t2 - t1))
                for (t1, rx1, _), (t2, rx2, _) in zip(kP, kP[1:])
                if hs <= t1 and t2 <= he and t2 > t1]
        ax.plot([q[0] for q in kpts], [q[1] / 1e6 for q in kpts],
                alpha=0.5, linewidth=1.0, color=KERNEL,
                label="kernel (por intervalo de amostra)")
        tp = [(t - hs, v / 1e6)
              for t, v in raw[f"{psw}_throughput_received"]
              if hs <= t <= he]
        ax.stem([q[0] for q in tp], [q[1] for q in tp], basefmt=" ",
                markerfmt="o", linefmt=GNMI,
                label="throughput (stale repetido)")
        bs = [(t1 - hs, (v2 - v1) * 8 / (t2 - t1) / 1e6)
              for (t1, v1), (t2, v2) in
              zip(raw[f"{psw}_bytes_received"],
                  raw[f"{psw}_bytes_received"][1:])
              if hs <= t1 and t2 <= he and t2 > t1 and v2 > v1]
        ax.stem([q[0] for q in bs], [q[1] for q in bs], basefmt=" ",
                markerfmt="s", linefmt=CH,
                label="Δbytes ×8 (passos do contador)")
        ax.axhline(20, color="gray", linestyle=":", linewidth=0.8)
        ax.set_xlabel("tempo desde o início do hold (s)")
        ax.set_ylabel("Mbit/s")

    # ── (c) degrau 0->20 ──
    def draw_c(ax):
        if tl.get("step") is None:
            ax.text(0.5, 0.5, "degrau pulado (orçamento)", ha="center",
                    va="center", transform=ax.transAxes, fontsize=9,
                    color="gray")
            ax.set_xlabel("tempo desde o degrau (s)")
            ax.set_ylabel("Mbit/s")
            return
        t_step = tl["step"]["t_step_cmd"]
        pts = [(t - t_step, v / 1e6)
               for t, v in raw[f"{psw}_throughput_received"]
               if t_step - 60 <= t <= t_step + HOLD_S]
        ax.stem([q[0] for q in pts], [q[1] for q in pts], basefmt=" ",
                markerfmt="o", linefmt=GNMI, label="throughput")
        kpts2 = [((t2 - t_step), (rx2 - rx1) * 8 / (t2 - t1) / 1e6)
                 for (t1, rx1, _), (t2, rx2, _) in zip(kP, kP[1:])
                 if t_step - 60 <= t1 and t2 <= t_step + HOLD_S
                 and t2 > t1]
        ax.plot([q[0] for q in kpts2], [q[1] for q in kpts2], alpha=0.5,
                linewidth=1.0, color=KERNEL,
                label="kernel (por intervalo de amostra)")
        pre = [v for t, v in raw[f"{psw}_throughput_received"]
               if t_step - 30 <= t < t_step]
        if pre:
            ax.axhline(sum(pre) / len(pre) / 1e6, color="orange",
                       linestyle="--", linewidth=1,
                       label=f"valor pré-degrau (stale): "
                             f"{sum(pre)/len(pre)/1e6:.1f} Mbit/s")
        ax.axvline(0, color="red", linestyle="--", linewidth=1,
                   label="degrau 0→20 Mbit/s")
        ax.axhline(20, color="gray", linestyle=":", linewidth=0.8)
        ax.set_xlabel("tempo desde o degrau (s)")
        ax.set_ylabel("Mbit/s")

    # ── (d) passos em segundos de tráfego (só com tráfego; log) ──
    def seg_rate(t):
        for g in tl["segments"]:
            if g["t_hold_start"] <= t <= g["t_hold_end"]:
                return f"{g['rate_mbit']} Mbit/s"
        if tl.get("step") and t >= tl["step"]["t_step_cmd"]:
            return "degrau"
        return "fora de hold"

    rcolors = {"5 Mbit/s": "#2E7D32", "20 Mbit/s": "#1565C0",
               "50 Mbit/s": "#E65100", "100 Mbit/s": "#6A1B9A",
               "degrau": "#C62828"}

    def draw_d(ax):
        series = sorted(raw[f"{psw}_bytes_received"])
        plotted = set()
        for (t1, v1), (t2, v2) in zip(series, series[1:]):
            if v2 <= v1:
                continue
            a, b_ = kernel_interp(kP, t2 - 5), kernel_interp(kP, t2)
            rate_MBps = ((b_[0] - a[0]) / 5 / 1e6
                         if a and b_ and b_[0] > a[0] else None)
            if not rate_MBps:
                continue
            lbl = seg_rate(t2)
            if lbl in ("fora de hold", "0 Mbit/s", "degrau"):
                continue  # sem tráfego/sem sentido no eixo log
            secs = (v2 - v1) / 1e6 / rate_MBps
            ax.plot(t2 - tl["t_phase0"], secs, marker="o", markersize=5,
                    linestyle="None", color=rcolors.get(lbl, "#000"),
                    label=lbl if lbl not in plotted else None)
            plotted.add(lbl)
        ax.set_yscale("log")
        ax.axhline(5, color="gray", linestyle=":", linewidth=0.8,
                   label="grade de export (5 s)")
        ax.set_xlabel("tempo desde o início da fase (s)")
        ax.set_ylabel("passo (s de tráfego)")

    # combinada (mantida) + painéis individuais E1_a..d
    fig, axes = plt.subplots(2, 2, figsize=(13, 8))
    draw_a(axes[0][0])
    draw_b(axes[0][1])
    draw_c(axes[1][0])
    draw_d(axes[1][1])
    axes[0][0].set_title("Erro do throughput e do cumulativo "
                         "(pontos = reps)", fontsize=9)
    axes[0][1].set_title("Hold de 20 Mbit/s (rep 1)", fontsize=9)
    axes[1][0].set_title("Resposta ao degrau 0→20 Mbit/s", fontsize=9)
    axes[1][1].set_title("Passos do contador em segundos de tráfego",
                         fontsize=9)
    for row in axes:
        for ax in row:
            ax.legend(fontsize=7)
    fig.tight_layout()
    for ext in ("png", "pdf"):
        path = f"{base}.{ext}"
        fig.savefig(path, dpi=300, bbox_inches="tight")
        print(f"Chart saved: {path}")
    plt.close(fig)
    for letra, fn in zip("abcd", (draw_a, draw_b, draw_c, draw_d)):
        _save_panel(plt, fn, base, letra)


if __name__ == "__main__":
    if "--run" in sys.argv:
        run_test(pilot_only="--pilot" in sys.argv)
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 E1_port_throughput_accuracy.py --run | --plot")
