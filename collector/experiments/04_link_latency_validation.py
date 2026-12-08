"""
04: Validação da latência de enlace reportada (Kafka direct)

HIPÓTESE (escrita ANTES da execução): o valor reportado em
sdn.link.latency é o MÍNIMO do RTT num buffer de ~60 sondas (~5 min),
porque o adaptador emite last/avg/max/min (translator.go:131-136) e o
coletor grava as quatro folhas na MESMA série (gnmi_manager.py:157-162,
otel.py:236-247) — última escrita vence.
Predições (cada uma pode refutar a hipótese):
 (a) após um step 0 -> 20 ms, o valor reportado só sobe quando as sondas
     de 0 ms saem da janela de 60 sondas (~300 s depois, mais a grade de
     exportação);
 (b) após a remoção do atraso, o valor reportado cai rápido (basta uma
     sonda não atrasada entrar na janela);
 (c) as séries de controle permanecem planas.

Desenho: atraso controlado injetado com tc netem no caminho REAL das
sondas (eth0 do switch, rede de gerência do Docker), com filtro u32
(ICMP echo-request, dst = IP do switch alvo) que isola UMA série
(s0 -> s1). Fase 1: linearidade da sonda contra ping independente a 1 s
(0/5/10/20 ms, 3 repetições em ordem aleatória). Fase 2: cadeia inteira
— 0 ms por 60 s, 20 ms por 360 s, remoção por 180 s, N=1 (estudo de
caso declarado, sem generalização). Séries amostradas: afetada (s0->s1)
+ controles (s0->s2, s2->s3) + ping independente com ts do host.

O experimento valida a CADEIA de medição (sonda -> adaptador ->
coletor -> ClickHouse); NÃO mede a latência dos enlaces emulados entre
switches: as sondas cruzam a ponte de gerência do Docker.

Critério de PARADA do piloto do filtro: baseline (sem netem) e depois
(prio+filtro+20 ms) medidos em rajadas INTERCALADAS no mesmo run; o
caminho ao alvo deve subir ~20 ms na mediana e os controles não podem
ter vazamento (mínimo depois <= mínimo antes + 2 ms — vazamento atrasa
todos os pacotes e eleva o mínimo; contenção de CPU eleva só a cauda).
Se houver vazamento, PARAR e reportar em vez de continuar como se
isolado; os contadores por classe do tc são gravados como evidência. O
netem é removido num bloco finally, com verificação (tc qdisc show)
antes do teardown.

Pré-requisitos: 4 devices / 8 links ativos / 8 séries de latência /
cobertura de séries de porta; retry de bring-up declarado. Orçamento da
execução: <= 20 min (fase 1 ~4 min + fase 2 ~10 min + rebuild/soak).

Run:  sudo ../../venv/bin/python3 04_link_latency_validation.py --run
Plot: python3 04_link_latency_validation.py --plot
Saída: output/results/04_latency_validation/ + output/04_link_latency_validation.{png,pdf}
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
                           "output", "results", "04_latency_validation")
DEVS = {"s0": "of:0000000000000001", "s1": "of:0000000000000002",
        "s2": "of:0000000000000003", "s3": "of:0000000000000004"}
PHASE1_SETTINGS = [0, 5, 10, 20]
PHASE1_REPS = 3
PHASE1_S = 20
P2_BASE_S = 60
P2_HOLD_S = 360
P2_POST_S = 180
STEP_MS = 20
RANDOM_SEED = 20261109
MAX_ATTEMPTS = 2
PRIOMAP = "2 2 2 2 2 2 2 2 1 1 1 1 1 1 1 1"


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


PING_RE = re.compile(r"time=([\d.]+)\s*(ms|usec|s)")


def ping_once(src, target, timeout=6):
    """Um ping do contêiner src ao target; retorna RTT em ms ou None."""
    r = docker("exec", src, "ping", "-c", "1", "-W", "2", target,
               timeout=timeout)
    if r.returncode != 0:
        return None
    m = PING_RE.search(r.stdout)
    if not m:
        return None
    val = float(m.group(1))
    if m.group(2) == "usec":
        val /= 1000.0
    elif m.group(2) == "s":
        val *= 1000.0
    return val


class PingSampler(threading.Thread):
    """Ping 1/s com timestamp do host; escreve '<ts> <rtt_ms>' por linha."""

    def __init__(self, src, target, path):
        super().__init__(daemon=True)
        self.src, self.target, self.path = src, target, path
        self._halt = threading.Event()
        self._f = open(path, "w")

    def run(self):
        while not self._halt.is_set():
            t = time.time()
            try:
                v = ping_once(self.src, self.target)
                if v is not None:
                    self._f.write(f"{t:.3f} {v:.3f}\n")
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


def load_ping(path):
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


# --- tc netem no eth0 do s0 (filtro: ICMP echo-request dst <alvo>) ---------

def tc(*args):
    return docker("exec", "s0", "tc", *args, timeout=30)


def tc_apply_base(target_ip):
    """prio root + filtro u32 (ICMP echo-request dst alvo) -> banda 1:1."""
    r1 = tc("qdisc", "replace", "dev", "eth0", "root", "handle", "1:",
            "prio", "bands", "3", "priomap", *PRIOMAP.split())
    r2 = tc("filter", "replace", "dev", "eth0", "protocol", "ip",
            "parent", "1:", "prio", "1", "u32",
            "match", "ip", "protocol", "1", "0xff",
            "match", "ip", "dst", f"{target_ip}/32",
            "match", "u32", "0x08000000", "0xff000000", "at", "20",
            "flowid", "1:1")
    return (r1.returncode, r1.stdout.strip()[-120:] if r1.stderr else "",
            r2.returncode, r2.stderr.strip()[-120:])


def tc_set_delay(ms):
    r = tc("qdisc", "change", "dev", "eth0", "parent", "1:1", "handle",
           "10:", "netem", "delay", f"{ms}ms")
    if r.returncode != 0:
        r = tc("qdisc", "add", "dev", "eth0", "parent", "1:1", "handle",
               "10:", "netem", "delay", f"{ms}ms")
    return r.returncode == 0, r.stderr.strip()[-120:]


def tc_remove():
    tc("qdisc", "del", "dev", "eth0", "root")


def tc_show():
    return docker("exec", "s0", "tc", "qdisc", "show", "dev", "eth0",
                  timeout=30).stdout.strip()


# --- verificação prévia ----------------------------------------------------

def verify():
    out = {}
    devices = onos_get("/devices")["devices"]
    links = onos_get("/links")["links"]
    out["n_devices"] = len(devices)
    out["n_links_active"] = sum(1 for l in links if l.get("state") == "ACTIVE")
    now = int(time.time())
    lat = ch_query(
        "SELECT Attributes['src_device'] AS src, Attributes['dst_device'] "
        "AS dst, count() AS c FROM otel_metrics_gauge "
        "WHERE MetricName = 'sdn.link.latency' "
        f"AND TimeUnix >= toDateTime64({now - 60}, 9) GROUP BY src, dst")
    out["latency_series"] = lat
    out["n_latency_series"] = len(lat)
    pcov = ch_query(
        "SELECT Attributes['device_id'] AS d, Attributes['port'] AS p, "
        "Attributes['direction'] AS dir, count() AS c FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({now - 60}, 9) GROUP BY d, p, dir")
    out["n_port_series"] = len(pcov)
    out["port_coverage"] = pcov
    out["ok"] = (out["n_devices"] == 4 and out["n_links_active"] == 8
                 and out["n_latency_series"] == 8 and out["n_port_series"] > 0)
    return out


def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def ping_burst(pairs, n):
    """n pings INTERCALADOS por par (contenção atinge todos os pares
    igualmente); retorna {rotulo: [rtt_ms]}."""
    out = {label: [] for label, _, _ in pairs}
    for _ in range(n):
        for label, src, dst in pairs:
            out[label].append(ping_once(src, dst))
    return out


def _med(xs):
    return median([v for v in xs if v is not None])


def _min(xs):
    vals = [v for v in xs if v is not None]
    return min(vals) if vals else None


def pilot(s1_ip, s2_ip, s0_ip):
    """Piloto antes/depois intercalado no MESMO run.

    Baseline (sem netem) e depois (prio+filtro+20 ms) medidos em rajadas
    intercaladas, para que contenção de CPU apareça nos dois caminhos na
    mesma janela. Vazamento do filtro atrasa TODOS os pacotes do caminho
    (eleva o mínimo em ~20 ms); contenção eleva apenas a cauda (o mínimo
    fica no baseline). Evidência direta: contadores de pacotes por classe
    do tc (a banda com netem deve carregar só o tráfego ao alvo)."""
    res = {}
    pairs = [("ref_s0_s1", "s0", s1_ip), ("ctl_s0_s2", "s0", s2_ip),
             ("ctl_s1_s0", "s1", s0_ip)]
    res["baseline"] = ping_burst(pairs, 8)
    res["baseline_medianas"] = {k: _med(v) for k, v in res["baseline"].items()}
    res["baseline_minimos"] = {k: _min(v) for k, v in res["baseline"].items()}

    res["applied"] = tc_apply_base(s1_ip)
    if res["applied"][0] != 0 or res["applied"][2] != 0:
        res["tc_error"] = str(res["applied"])
        tc_remove()
        return False, res
    ok_delay, err = tc_set_delay(STEP_MS)
    res["delay_applied"] = ok_delay
    if not ok_delay:
        res["tc_error"] = err
        tc_remove()
        return False, res
    time.sleep(3)
    res["depois"] = ping_burst(pairs, 8)
    res["medianas_depois"] = {k: _med(v) for k, v in res["depois"].items()}
    res["minimos_depois"] = {k: _min(v) for k, v in res["depois"].items()}
    # evidência: quais classes carregaram pacotes (a banda 1:1/netem deve
    # carregar apenas o tráfego ICMP ao alvo)
    res["tc_class_stats"] = docker("exec", "s0", "tc", "-s", "class",
                                   "show", "dev", "eth0").stdout
    res["tc_filter_stats"] = docker("exec", "s0", "tc", "-s", "filter",
                                    "show", "dev", "eth0").stdout

    b_ref, b_c1, b_c2 = (res["baseline_medianas"][k] for k in
                          ("ref_s0_s1", "ctl_s0_s2", "ctl_s1_s0"))
    a_ref, a_c1, a_c2 = (res["medianas_depois"][k] for k in
                         ("ref_s0_s1", "ctl_s0_s2", "ctl_s1_s0"))
    mn_c1 = res["minimos_depois"]["ctl_s0_s2"]
    mn_c2 = res["minimos_depois"]["ctl_s1_s0"]
    mb_c1 = res["baseline_minimos"]["ctl_s0_s2"]
    mb_c2 = res["baseline_minimos"]["ctl_s1_s0"]
    res["criterios"] = {
        "ref_subiu_20ms": (a_ref is not None and b_ref is not None
                           and a_ref - b_ref >= STEP_MS * 0.75),
        "ctl_s0_s2_sem_vazamento": (mn_c1 is not None and mb_c1 is not None
                                    and mn_c1 - mb_c1 <= 2.0),
        "ctl_s1_s0_sem_vazamento": (mn_c2 is not None and mb_c2 is not None
                                     and mn_c2 - mb_c2 <= 2.0),
    }
    # séries de porta ainda fluindo (o filtro não pode ter travado o gNMI)
    now = int(time.time())
    n_rows = ch_query(
        "SELECT count() AS c FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({now - 15}, 9)")[0]["c"]
    res["port_rows_last_15s"] = int(n_rows)
    res["passed"] = (all(res["criterios"].values()) and int(n_rows) > 0)
    tc_set_delay(0)  # volta a 0; estrutura prio+filtro permanece
    return res["passed"], res


def run_phase(res_dir):
    out = {"t_phase0": ts()}
    samplers = []
    try:
        ips = {n: container_ip(n) for n in ("s0", "s1", "s2", "s3")}
        out["ips"] = ips
        out["verify"] = verify()
        out["t_verify_end"] = ts()
        print(f"[04] verify: devices={out['verify']['n_devices']} "
              f"links={out['verify']['n_links_active']} "
              f"lat_series={out['verify']['n_latency_series']} "
              f"port_series={out['verify']['n_port_series']}", flush=True)
        if not out["verify"]["ok"]:
            out["aborted"] = ("verificação prévia falhou: "
                              f"{out['verify']}")
            return out

        # pings de referência (1/s) durante toda a medição
        sref = PingSampler("s0", ips["s1"],
                           os.path.join(res_dir, "ping_s0_s1.log"))
        sctl = PingSampler("s0", ips["s2"],
                           os.path.join(res_dir, "ping_s0_s2.log"))
        sref.start(); sctl.start()
        samplers = [sref, sctl]

        # --- piloto do filtro (critério de PARADA) ---
        passed, out["pilot"] = pilot(ips["s1"], ips["s2"], ips["s0"])
        p = out["pilot"]
        print(f"[04] piloto: passed={passed} "
              f"ref med antes/depois="
              f"{p.get('baseline_medianas', {}).get('ref_s0_s1')}/"
              f"{p.get('medianas_depois', {}).get('ref_s0_s1')} "
              f"ctl_s0_s2 min antes/depois="
              f"{p.get('baseline_minimos', {}).get('ctl_s0_s2')}/"
              f"{p.get('minimos_depois', {}).get('ctl_s0_s2')} "
              f"ctl_s1_s0 min antes/depois="
              f"{p.get('baseline_minimos', {}).get('ctl_s1_s0')}/"
              f"{p.get('minimos_depois', {}).get('ctl_s1_s0')} "
              f"criterios={p.get('criterios')}", flush=True)
        if not passed:
            out["aborted"] = "piloto do filtro falhou (isolamento não confirmado)"
            return out
        # base prio+filtro permanece ativa com delay 0

        # --- fase 1: linearidade da sonda, ordem aleatória ---
        rng = random.Random(RANDOM_SEED)
        seq = [ms for ms in PHASE1_SETTINGS for _ in range(PHASE1_REPS)]
        rng.shuffle(seq)
        out["phase1_seq"] = seq
        out["markers"] = []
        for ms in seq:
            ok, err = tc_set_delay(ms)
            if not ok:
                out["aborted"] = f"tc_set_delay({ms}) falhou: {err}"
                return out
            out["markers"].append({"phase": 1, "t": ts(), "delay_ms": ms})
            time.sleep(PHASE1_S)
        ok, err = tc_set_delay(0)
        if not ok:
            out["aborted"] = f"tc_set_delay(0) falhou: {err}"
            return out

        # --- fase 2: cadeia inteira ---
        out["markers"].append({"phase": 2, "event": "base", "t": ts(),
                               "delay_ms": 0})
        time.sleep(P2_BASE_S)
        ok, err = tc_set_delay(STEP_MS)
        if not ok:
            out["aborted"] = f"tc_set_delay({STEP_MS}) falhou: {err}"
            return out
        out["markers"].append({"phase": 2, "event": "step", "t": ts(),
                               "delay_ms": STEP_MS})
        time.sleep(P2_HOLD_S)
        ok, err = tc_set_delay(0)
        if not ok:
            out["aborted"] = f"tc_set_delay(0) na remoção falhou: {err}"
            return out
        out["markers"].append({"phase": 2, "event": "removal", "t": ts(),
                               "delay_ms": 0})
        time.sleep(P2_POST_S)
        out["t_measure_end"] = ts()

        # --- séries no ClickHouse, DENTRO do fixture (antes do teardown) ---
        t0 = int(out["t_verify_end"]) - 5
        t1 = int(out["t_measure_end"]) + 2
        rows = ch_query(
            "SELECT toUnixTimestamp(TimeUnix) AS t, "
            "Attributes['src_device'] AS src, Attributes['dst_device'] AS dst, "
            "Value AS v FROM otel_metrics_gauge "
            "WHERE MetricName = 'sdn.link.latency' "
            f"AND TimeUnix >= toDateTime64({t0}, 9) "
            f"AND TimeUnix <= toDateTime64({t1}, 9) ORDER BY t")
        out["latency_rows"] = rows
        print(f"[04] latency_rows capturadas: {len(rows)}", flush=True)
        return out
    finally:
        tc_remove()
        out["tc_show_after_removal"] = tc_show()
        for s in samplers:
            try:
                s.stop()
            except Exception as e:
                print(f"[04] erro ao parar sampler: {e}", flush=True)
        print(f"[04] finally: netem removido; tc show: "
              f"{out['tc_show_after_removal'][:120]}", flush=True)


# --- análise ----------------------------------------------------------------

def series_of(rows, src, dst):
    return sorted((int(r["t"]), float(r["v"])) for r in rows
                  if r["src"] == src and r["dst"] == dst)


def pings_in(pings, t0, t1):
    return [v for t, v in pings if t0 <= t <= t1]


def analyze(res_dir, res):
    p_ref = load_ping(os.path.join(res_dir, "ping_s0_s1.log"))
    p_ctl = load_ping(os.path.join(res_dir, "ping_s0_s2.log"))
    ips = res["ips"]
    rows = res["latency_rows"]
    aff = series_of(rows, DEVS["s0"], ips["s1"])
    c1 = series_of(rows, DEVS["s0"], ips["s2"])
    c2 = series_of(rows, DEVS["s2"], ips["s3"])
    res["series"] = {"afetada": len(aff), "controle1": len(c1),
                     "controle2": len(c2)}

    # fase 1: mediana do ping de referência por ajuste (2 s de acomodação)
    p1 = [m for m in res["markers"] if m["phase"] == 1]
    per_setting = {ms: [] for ms in PHASE1_SETTINGS}
    for i, m in enumerate(p1):
        t_end = p1[i + 1]["t"] if i + 1 < len(p1) else m["t"] + PHASE1_S
        vals = pings_in(p_ref, m["t"] + 2, t_end)
        if vals:
            per_setting[m["delay_ms"]].append(round(median(vals), 3))
    res["fase1"] = {
        "mediana_por_ajuste": {str(k): v for k, v in per_setting.items()},
        "mediana_por_setting": {
            str(ms): round(median(v), 3) if v else None
            for ms, v in per_setting.items()},
    }
    pts = [(ms, med) for ms, v in per_setting.items() for med in v]
    if len(pts) >= 2:
        xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        denom = sum((x - mx) ** 2 for x in xs)
        slope = (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
                 if denom else None)
        res["fase1"]["inclinacao_ajustada"] = (round(slope, 3)
                                               if slope is not None else None)
        res["fase1"]["mediana_menos_injetado"] = {
            str(ms): round(median(v) - ms, 3) if v else None
            for ms, v in per_setting.items()}

    # fase 2
    m_base = next(m for m in res["markers"] if m.get("event") == "base")
    m_step = next(m for m in res["markers"] if m.get("event") == "step")
    m_rem = next(m for m in res["markers"] if m.get("event") == "removal")
    tb, ts_, tr = m_base["t"], m_step["t"], m_rem["t"]

    def vals_in(series, t0, t1):
        return [v for t, v in series if t0 <= t <= t1]

    base_aff = vals_in(aff, tb, ts_)
    res["fase2"] = {}
    res["fase2"]["baseline_afetada"] = {
        "mediana": round(median(base_aff), 3) if base_aff else None,
        "n": len(base_aff)}
    thr = (median(base_aff) + STEP_MS / 2) if base_aff else None

    # (a) tempo morto do step
    after = [(t, v) for t, v in aff if t >= ts_]
    rise = next(((t, v) for t, v in after if thr is not None and v > thr),
                None)
    res["fase2"]["step_primeira_subida"] = {
        "t_desde_step_s": round(rise[0] - ts_, 1) if rise else None,
        "v": round(rise[1], 3) if rise else None}

    # regime: fim do hold (janela de 60 sondas ~300 s totalmente dentro)
    settled = vals_in(aff, ts_ + 300, tr)
    res["fase2"]["regime_20ms"] = {
        "mediana": round(median(settled), 3) if settled else None,
        "n": len(settled)}
    ref_hold = pings_in(p_ref, ts_ + 300, tr)
    res["fase2"]["referencia_regime_20ms"] = (
        round(median(ref_hold), 3) if ref_hold else None)

    # (b) resposta à remoção
    post = [(t, v) for t, v in aff if t >= tr]
    drop = next(((t, v) for t, v in post if thr is not None and v < thr),
                None)
    res["fase2"]["remocao_primeira_queda"] = {
        "t_desde_remocao_s": round(drop[0] - tr, 1) if drop else None,
        "v": round(drop[1], 3) if drop else None}

    # (c) controles planos na fase 2 inteira
    res["fase2"]["controles"] = {}
    for name, s in (("controle1_s0_s2", c1), ("controle2_s2_s3", c2)):
        vals = vals_in(s, tb, tr + P2_POST_S)
        res["fase2"]["controles"][name] = {
            "min": round(min(vals), 3) if vals else None,
            "max": round(max(vals), 3) if vals else None,
            "n": len(vals),
            "plana": (max(vals) - min(vals)) < 1.0 if vals else None}
    ctl_pings = pings_in(p_ctl, tb, tr + P2_POST_S)
    res["fase2"]["referencia_controle_mediana"] = (
        round(median(ctl_pings), 3) if ctl_pings else None)

    # fração de exports com valor novo (afetada, fase 2)
    exports = len(aff)
    news = sum(1 for (ta, va), (tb2, vb) in zip(aff, aff[1:]) if va != vb)
    res["fase2"]["exports_afetada"] = exports
    res["fase2"]["exports_com_valor_novo"] = news

    # veredito das predições (cada uma pode refutar a hipótese)
    dt_rise = res["fase2"]["step_primeira_subida"]["t_desde_step_s"]
    dt_drop = res["fase2"]["remocao_primeira_queda"]["t_desde_remocao_s"]
    res["predicoes"] = {
        "a_step_lento": ("consistente com mínimo (~300 s)"
                         if dt_rise is not None and dt_rise >= 240
                         else ("REFUTA a hipótese do mínimo"
                               if dt_rise is not None and dt_rise < 60
                               else "intermediário/não conclusivo"
                               if dt_rise is not None else
                               "não subiu na janela (refuta a cadeia)")),
        "b_remocao_rapida": ("consistente com mínimo"
                             if dt_drop is not None and dt_drop <= 30
                             else "não conclusivo" if dt_drop is not None
                             else "não caiu na janela pós-remoção"),
        "c_controles_planos": ("consistente" if all(
            v["plana"] for v in res["fase2"]["controles"].values())
            else "REFUTA o isolamento"),
    }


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


def run_test():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== 04: validação da latência de enlace ===", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[04] tentativa {attempt}/{MAX_ATTEMPTS}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[04] scenario pronto: {s.num_devices} devices", flush=True)
            try:
                res = run_phase(RESULTS_DIR)
            except Exception as e:
                import traceback
                res = {"aborted": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-2000:]}
                print(f"[04] ERRO: {res['aborted']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["attempt"] = attempt
            res["meta"]["retries_declarados"] = attempt - 1
            res["meta"]["duracao_fases_s"] = {
                "fase1": len(PHASE1_SETTINGS) * PHASE1_REPS * PHASE1_S,
                "fase2": P2_BASE_S + P2_HOLD_S + P2_POST_S}
            if res.get("aborted") and attempt < MAX_ATTEMPTS:
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[04] abortou ({res['aborted']}) — re-subindo",
                      flush=True)
                continue
            if not res.get("aborted"):
                analyze(RESULTS_DIR, res)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[04] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted"):
        print("run abortado — sem plot")
        return
    m_step = next(m for m in s["markers"] if m.get("event") == "step")
    m_rem = next(m for m in s["markers"] if m.get("event") == "removal")
    m_base = next(m for m in s["markers"] if m.get("event") == "base")
    ts_, tr, tb = m_step["t"], m_rem["t"], m_base["t"]
    ips = s["ips"]
    rows = s["latency_rows"]

    def series_of(src, dst):
        # apenas a janela da fase 2 (base -> fim da remoção)
        return sorted((int(r["t"]), float(r["v"])) for r in rows
                      if r["src"] == src and r["dst"] == dst
                      and int(r["t"]) >= int(tb) - 5)

    aff = series_of(DEVS["s0"], ips["s1"])
    c1 = series_of(DEVS["s0"], ips["s2"])
    c2 = series_of(DEVS["s2"], ips["s3"])
    step_ms = STEP_MS

    def _fig_text_overlaps(fig, name, max_print=10):
        """Pares de textos com bbox sobreposto (>4 px²). Só considera ticks
        cujo VALOR está na vista (ticks fora de xlim/ylim não são
        desenhados — evita falso positivo)."""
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
    ax.plot([t - ts_ for t, _ in aff], [v for _, v in aff],
            label="série com atraso injetado", color="#2E7D32",
            linewidth=1.2)
    # dois controles sobrepostos, UMA entrada de legenda
    ax.plot([t - ts_ for t, _ in c1], [v for _, v in c1],
            label="séries de controle (2, sobrepostas)", color="#9E9E9E",
            linewidth=1.0)
    ax.plot([t - ts_ for t, _ in c2], [v for _, v in c2],
            color="#9E9E9E", linewidth=1.0)
    xs = [-P2_BASE_S, 0, 0, P2_HOLD_S, P2_HOLD_S,
          P2_HOLD_S + P2_POST_S]
    ys = [0, 0, step_ms, step_ms, 0, 0]
    ax.plot(xs, ys, label=f"atraso injetado ({step_ms} ms)", color="black",
            linestyle="--", linewidth=1.0)
    ax.axvline(300, color="black", linestyle=":", linewidth=0.9,
               label="fim da janela de 60 sondas")
    ax.set_xlabel("tempo desde o início do atraso injetado (s)", fontsize=9)
    ax.set_ylabel("latência reportada (ms)", fontsize=9)
    ax.set_ylim(-1, None)  # evita tick negativo do eixo y colidindo com o x
    ax.tick_params(labelsize=9)
    ax.set_title("Latência reportada sob atraso injetado na cadeia de "
                 f"medição ({step_ms} ms)", fontsize=9)
    # legenda ABAIXO dos eixos (2 colunas), sem cobrir dados
    fig.legend(loc="outside lower center", ncols=2, fontsize=9,
               framealpha=0.9)
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "04_link_latency_validation")
    for ext in ("png", "pdf"):
        fig.savefig(f"{base}.{ext}", dpi=300)
        print(f"Chart saved: {base}.{ext}")
    n = len(ax.lines)
    print(f"  [artistas] 04: {n} linhas plotadas")
    if n == 0:
        raise RuntimeError("04: axes sem artistas plotados")
    # data check por linha: pontos dentro dos limites
    for line in ax.lines:
        xd, yd = line.get_xdata(), line.get_ydata()
        if len(xd) == 0:
            raise RuntimeError("04: linha sem dados")
    _fig_text_overlaps(fig, "04")
    # bbox da legenda inteira dentro da figura (axes-level e fig.legends)
    fig.canvas.draw()
    legs = ([ax.get_legend()] if ax.get_legend() else []) + list(fig.legends)
    for leg in legs:
        bb = leg.get_window_extent(fig.canvas.get_renderer())
        fbb = fig.get_window_extent(fig.canvas.get_renderer())
        if not (bb.x0 >= fbb.x0 and bb.x1 <= fbb.x1
                and bb.y0 >= fbb.y0 and bb.y1 <= fbb.y1):
            print("PROBLEMA: legenda fora da figura")
        # legenda não pode sobrepor a área de dados do axes
        abb = ax.get_window_extent(fig.canvas.get_renderer())
        if bb.overlaps(abb):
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
        print(f"[04] reanalisado -> {RESULTS_DIR}/summary.json")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 04_link_latency_validation.py --run | --plot")
