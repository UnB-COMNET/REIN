"""
08: Ciclo fechado — da intenção à reação do supervisor (Kafka direct)

HIPÓTESE REVISTA (escrita ANTES da execução; a original fica registrada):
o atraso da injeção da degradação até a detecção pelo supervisor é
dominado pela inércia da estatística de latência — o mínimo do RTT na
janela de ~60 sondas (~5 s cada, ~300 s; experimento 04) — mais até UM
ciclo do supervisor (**~13,3 s medidos no primeiro run** —
MONITOR_INTERVAL=5 é só o sleep; o trabalho do ciclo, descoberta via
docker/ovs-vsctl, domina) e o processamento: esperado **~300-320 s** até
o log CRITICAL. HIPÓTESE ORIGINAL (revistada pelo ciclo medido): o mesmo
com ciclo de 5 s, esperado ~300-310 s. Cada parte pode refutar: detecção
muito antes de ~300 s (outra estatística dominaria), caminho que não
muda após o recálculo (solver não guiado pela latência), tráfego que
não migra (instalação falha), reação na janela de controle (falso
positivo).

PRIMEIRO RUN (anomalia, não falha do supervisor): a primeira execução
degradou o par REVERSO (ES->MG), que o KPI direcional do supervisor não
soma (ele soma os pares na direção cliente->servidor do caminho):
nenhuma detecção; não refuta a hipótese; ciclo real medido 13,3 s; RJ
ausente nos estados do deployer naquele run.

CORREÇÃO DE CÓDIGO DE APLICAÇÃO FEITA PARA O EXPERIMENTO (aprovada,
commitada separadamente pelo usuário): deployer/classes/onos.py:22,
"students" mapeado de 192.168.0.0/24 (endereço de REDE) para
192.168.0.2/32 (host cl0) — sem isso o deploy da intenção aborta
(ValueError em cdn_qoe.IP_TO_ESTADO_CLIENTE).

Desenho: intenção via POST /deploy (grupo students, serviço cdn-qoe);
o deployer calcula o caminho pela matriz de latências do ClickHouse,
instala fluxos L3 bidirecionais e notifica o supervisor (ciclo de 5 s,
KPIs RTT_ms — soma dos RTTs dos enlaces do caminho, Critical > 90 ms —
e Vazao_Mbps — média móvel de 5 amostras, Critical < 15 Mbps).
Degradação controlada: netem +100 ms com filtro u32 (ICMP echo-request,
dst = IP do próximo salto do caminho ativo) no eth0 de s0 — o método do
experimento 04, isolamento provado; é a única degradação que leva o
RTT_ms a Critical E muda a entrada do solver (troca real de caminho).
A inércia de ~300 s limita N: **N=2 obrigatórios (dois casos, não uma
distribuição) + uma 3ª repetição se o orçamento estendido (~35 min,
aceito pelo usuário) couber**; o PILOTO (deploy + tráfego ponta a ponta
+ uma injeção vigiada até a detecção) É a repetição 1 se passar; falha
no piloto -> STOP.

Controle sem degradação: 60 s = 12 ciclos do supervisor; o critério é
"nenhum falso positivo em 12 ciclos" (linhas CRITICAL / drift_detected),
não "o supervisor não reage".

Instante da degradação — três fontes comparadas (divergências
reportadas): (1) ts do host no comando tc; (2) POST /metrics/degrade
(que APENAS registra o timestamp em memória, routes.py:77-82 — nada
injeta); (3) primeiro valor refletindo no ClickHouse (série do par
degradado). Fases nos grids de 5 s e idade da sonda mais antiga na
janela de 60 registradas por repetição (a inércia varia ~270-300 s com
a fase, como no 04).

Se o solver NÃO trocar o caminho após a detecção: reportar "detectou e
solicitou recálculo, mas o caminho não mudou" com as evidências (fluxos
REST, contadores kernel) — sem forçar resultado.

Verificação prévia: 4 devices / 8 links / 8 séries de latência / linhas
de porta; retry de bring-up declarado. Orçamento da medição: <= 20 min
(bring-up fora): deploy ~1,5; controle 1; rep = detecção <=400 s +
reação <=90 s + limpeza ~45 s; 2 reps ~15; captura 0,5. Dados brutos
DENTRO do fixture antes do teardown.

Run:  sudo ../../venv/bin/python3 08_closed_loop.py --run
Plot: python3 08_closed_loop.py --plot
Saída: output/results/08_closed_loop/ + output/08_closed_loop.{png,pdf}
"""
import json
import os
import re
import subprocess
import sys
import threading
import time

import requests

from _utils import ch_query
import scenario

plt = None

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "output", "results", "08_closed_loop")
INTENT = "define intent stnIntent: for group('students') add service('cdn-qoe')"
DEPLOYER = "http://localhost:5000"
SUPERVISOR = "http://localhost:5151"
DEV_S0 = "of:0000000000000001"
DEVS = ["of:0000000000000001", "of:0000000000000002",
        "of:0000000000000003", "of:0000000000000004"]
NETEM_MS = 100
IPERF_M = 30
CONTROL_S = 60
DETECT_TIMEOUT_S = 400
REACT_TIMEOUT_S = 90
N_REPS = 2
MAX_ATTEMPTS = 2
PRIOMAP = "2 2 2 2 2 2 2 2 1 1 1 1 1 1 1 1"


def sh(*args, timeout=60):
    return subprocess.run(list(args), capture_output=True, text=True,
                          timeout=timeout)


def docker(*args, timeout=60):
    return sh("docker", *args, timeout=timeout)


def onos_get(path):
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
    """Amostra rx_bytes de uma porta a cada ~1 s com timestamp do host."""

    def __init__(self, iface, path):
        super().__init__(daemon=True)
        self.iface, self.path = iface, path
        self.latest = None
        self._halt = threading.Event()
        self._f = open(path, "w")

    def _read(self):
        r = docker("exec", "s0", "cat",
                   f"/sys/class/net/{self.iface}/statistics/rx_bytes",
                   timeout=15)
        return int(r.stdout.strip()) if r.returncode == 0 else None

    def run(self):
        while not self._halt.is_set():
            t = time.time()
            try:
                v = self._read()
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


# --- tc netem no eth0 de um switch (filtro ICMP echo-request dst <alvo>) ---

def tc(container, *args):
    return docker("exec", container, "tc", *args, timeout=30)


def tc_apply_base(container, target_ip):
    r1 = tc(container, "qdisc", "replace", "dev", "eth0", "root",
            "handle", "1:", "prio", "bands", "3", "priomap",
            *PRIOMAP.split())
    r2 = tc(container, "filter", "replace", "dev", "eth0", "protocol",
            "ip", "parent", "1:", "prio", "1", "u32",
            "match", "ip", "protocol", "1", "0xff",
            "match", "ip", "dst", f"{target_ip}/32",
            "match", "u32", "0x08000000", "0xff000000", "at", "20",
            "flowid", "1:1")
    return r1.returncode == 0 and r2.returncode == 0


def tc_set_delay(container, ms):
    r = tc(container, "qdisc", "change", "dev", "eth0", "parent", "1:1",
           "handle", "10:", "netem", "delay", f"{ms}ms")
    if r.returncode != 0:
        r = tc(container, "qdisc", "add", "dev", "eth0", "parent", "1:1",
               "handle", "10:", "netem", "delay", f"{ms}ms")
    return r.returncode == 0


def tc_remove(container):
    tc(container, "qdisc", "del", "dev", "eth0", "root")


def tc_show(container):
    return docker("exec", container, "tc", "qdisc", "show", "dev", "eth0",
                  timeout=30).stdout.strip()


# --- logs estruturados (otel_logs) -----------------------------------------

def logs_query(t_from, t_to, service=None):
    cond = f"Timestamp >= fromUnixTimestamp64Milli({int(t_from*1000)}) " \
           f"AND Timestamp <= fromUnixTimestamp64Milli({int(t_to*1000)})"
    if service:
        cond += f" AND ServiceName = '{service}'"
    return ch_query(
        "SELECT toUnixTimestamp64Milli(Timestamp) AS tms, "
        "ServiceName AS svc, SeverityText AS sev, Body, LogAttributes "
        "AS attrs FROM otel_logs "
        f"WHERE {cond} ORDER BY tms")


def wait_for_log(predicate, t_from, timeout, poll=5.0):
    """Espera uma linha de log aparecer no ClickHouse; retorna (t_registro,
    linha) ou None. O Timestamp é o instante de criação do registro."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = logs_query(t_from, time.time() + 5)
        for r in rows:
            if predicate(r):
                return int(r["tms"]) / 1000.0, r
        time.sleep(poll)
    return None


# --- ONOS: snapshot de fluxos ----------------------------------------------

def flows_snapshot():
    """{device: [flow ids]} — mudanças mostram instalação/remoção."""
    out = {}
    for d in DEVS:
        flows = onos_get(f"/flows/{d}").get("flows", [])
        out[d] = sorted(f.get("id", "") for f in flows)
    return out


def flows_count(snap):
    return {d: len(v) for d, v in snap.items()}


# --- supervisor /metrics ----------------------------------------------------

def sup_metrics():
    r = requests.get(f"{SUPERVISOR}/metrics", timeout=10)
    r.raise_for_status()
    return r.json()


# --- verificação prévia ------------------------------------------------------

def verify():
    out = {}
    out["n_devices"] = len(onos_get("/devices")["devices"])
    out["n_links_active"] = sum(
        1 for l in onos_get("/links")["links"]
        if l.get("state") == "ACTIVE")
    now = int(time.time())
    lat = ch_query(
        "SELECT countDistinct(Attributes['src_device'], "
        "Attributes['dst_device']) AS c FROM otel_metrics_gauge "
        "WHERE MetricName = 'sdn.link.latency' "
        f"AND TimeUnix >= toDateTime64({now - 60}, 9)")
    out["n_latency_series"] = int(lat[0]["c"]) if lat else 0
    prow = ch_query(
        "SELECT count() AS c FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({now - 60}, 9)")
    out["port_rows_last_60s"] = int(prow[0]["c"]) if prow else 0
    out["ok"] = (out["n_devices"] == 4 and out["n_links_active"] == 8
                 and out["n_latency_series"] == 8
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
            "dirty_application_files": app,
            "dirty_classification":
                "nenhum arquivo de aplicação" if not app else str(app)}


def grid_phase(metric, table, t_before):
    """Fase do grid: idade da última amostra <= t_before (s)."""
    row = ch_query(
        f"SELECT max(toUnixTimestamp64Milli(TimeUnix)) AS m FROM {table} "
        f"WHERE MetricName = '{metric}' "
        f"AND TimeUnix <= fromUnixTimestamp64Milli({int(t_before*1000)})")
    if row and row[0]["m"]:
        return round(t_before - int(row[0]["m"]) / 1000.0, 1)
    return None


ESTADOS_RE = re.compile(r"estados=\[([^\]]*)\]")
PATH_RE = re.compile(r"path received: (\[\[.*?\]\])")


def parse_estados(body):
    m = ESTADOS_RE.search(body)
    if not m:
        return []
    return [x.strip().strip("'") for x in m.group(1).split(",")
            if x.strip()]


def parse_path(body):
    m = PATH_RE.search(body)
    if not m:
        return None
    try:
        return json.loads(m.group(1).replace("'", '"'))
    except Exception:
        return None


STATE_TO_CONTAINER = {"ES": "s0", "MG": "s1", "RJ": "s2", "SP": "s3"}


def injection_target_from_path(estados, path):
    """Alvo da injeção derivado do path NOTIFICADO (o que o KPI soma).

    O supervisor soma RTT_MATRIX[a][b] para cada aresta [a,b] DO PATH,
    NA DIREÇÃO LISTADA — e o solver não garante ordem cliente->servidor
    (observado: [[0,2],[1,0]] = (RJ,ES),(SP,RJ)). Regra: a aresta que
    contém ES (servidor); o par é (estados[a] -> estados[b]) como
    listado; o nó 'via' é o não-ES da aresta (o meio do caminho).
    Retorna (container_de_origem_sonda, container_de_destino_sonda,
    container_do_meio) ou None."""
    if not estados or not path:
        return None
    try:
        es_idx = estados.index("ES")
    except ValueError:
        return None
    edge = next((e for e in path if es_idx in (e[0], e[1])), None)
    if edge is None:
        edge = path[0]
    a, b = edge
    src_state, dst_state = estados[a], estados[b]
    via_state = dst_state if src_state == "ES" else src_state
    return (STATE_TO_CONTAINER.get(src_state),
            STATE_TO_CONTAINER.get(dst_state),
            STATE_TO_CONTAINER.get(via_state))


REQUIRED_STATES = {"SP", "ES", "MG", "RJ"}


def deploy_intent():
    """POST /deploy; espera intent_deploy + New path received.
    Sempre registra t_intent, HTTP, corpo (head) e estados (None se não
    chegou); falhou=None quando OK."""
    t_intent = ts()
    r = requests.post(f"{DEPLOYER}/deploy", json={"intent": INTENT},
                      timeout=120)
    dep = {"t_intent": t_intent, "http": r.status_code,
           "http_body": (r.text or "")[:800], "estados": None}
    got = wait_for_log(
        lambda row: row["svc"] == "deployer"
        and row["attrs"].get("event_type") == "intent_deploy",
        t_intent - 2, 60)
    if got:
        dep["intent_deploy_event"] = {"t": got[0], "attrs": got[1]["attrs"]}
    if r.status_code != 200 or got is None:
        dep["falhou"] = (f"HTTP {r.status_code}; evento intent_deploy "
                         f"{'ok' if got else 'ausente'}")
        return dep
    got2 = wait_for_log(
        lambda row: row["svc"] == "supervisor"
        and "New path received" in row["Body"],
        t_intent - 2, 30)
    if got2 is None:
        dep["falhou"] = "supervisor não notificado"
        return dep
    dep.update({"t_path_computed": got[0], "t_notify": got2[0],
                "estados": parse_estados(got2[1]["Body"]),
                "path": parse_path(got2[1]["Body"]),
                "notify_body": got2[1]["Body"][:200]})
    return dep


def deploy_until_valid(out, max_attempts=3, spacing=20):
    """Deploy até válido: HTTP 200 + os 4 nós nos estados.

    Retry APENAS por falha de descoberta de nó (500 com 'is not in list'
    ou 200 com nós ausentes); qualquer outra falha PARA o piloto. Cada
    tentativa (hora, HTTP, corpo, estados) fica em out['deploys'].
    Retorna (dep_escolhido, classificacao)."""
    last_ok = None
    dep = None
    for attempt in range(1, max_attempts + 1):
        dep = deploy_intent()
        dep["attempt"] = attempt
        out["deploys"].append(dep)
        estados = dep.get("estados") or []
        faltam = sorted(REQUIRED_STATES - set(estados))
        if not dep.get("falhou"):
            last_ok = dep
            if not faltam:
                return dep, "ok"
            motivo = f"200 com nós ausentes: {faltam}"
        else:
            if "is not in list" not in dep.get("http_body", ""):
                # não é descoberta de nó → PARA (regra aprovada)
                return dep, "falha_outra"
            motivo = dep["falhou"]
        print(f"[08] deploy tentativa {attempt}/{max_attempts}: {motivo} "
              f"— retry em {spacing}s (declarado)", flush=True)
        if attempt < max_attempts:
            time.sleep(spacing)
    return (last_ok or dep), "esgotadas_tentativas"


def wait_vazao_normal(t_from, timeout=180):
    """Espera o aquecimento do KPI de vazão após um novo caminho: o
    primeiro ciclo com Vazao_Mbps P3=+1 (Normal). CRITICALs no período
    são 'de aquecimento' — comportamento MEDIDO do supervisor (a janela
    zera a cada caminho e a média sobe devagar), registrados com o
    recálculo espúrio que disparam. Fora da medição.

    Caso INERTE (loteria de cobertura): se nenhuma linha Vazao aparece
    em ~5 ciclos e a série que o supervisor lê (sdn.port.throughput de
    of:...01, porta 3, sent — services.py:155) está ausente, o KPI de
    vazão nunca é avaliado nesta subida — declara 'inerte' e segue (o
    KPI primário do experimento é o RTT, avaliado normalmente).
    Retorna (status, t_normal, criticals, recalcs); status in
    'normal' | 'inerte' | 'timeout'."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        rows = logs_query(t_from, time.time() + 5, service="supervisor")
        normal = next((int(r["tms"]) / 1000.0 for r in rows
                       if "KPI Vazao_Mbps" in r["Body"]
                       and "P3=+1 (Normal)" in r["Body"]), None)
        if normal is not None:
            crits = [(int(r["tms"]) / 1000.0, r["Body"]) for r in rows
                     if "health CRITICAL" in r["Body"]]
            dep_rows = logs_query(t_from, normal + 5, service="deployer")
            recalcs = [int(r["tms"]) / 1000.0 for r in dep_rows
                       if r["attrs"].get("event_type") == "intent_recalculate"]
            return "normal", normal, crits, recalcs
        # sem linha Vazao em ~5 ciclos: série que o supervisor lê existe?
        if time.time() - t_from > 75 and not any(
                "KPI Vazao_Mbps" in r["Body"] for r in rows):
            now = int(time.time())
            n = ch_query(
                "SELECT count() AS c FROM otel_metrics_gauge "
                "WHERE MetricName = 'sdn.port.throughput' "
                "AND Attributes['device_id'] = 'of:0000000000000001' "
                "AND Attributes['port'] = '3' "
                "AND Attributes['direction'] = 'sent' "
                f"AND TimeUnix >= toDateTime64({now - 60}, 9)")
            if n and int(n[0]["c"]) == 0:
                return "inerte", None, [], []
        time.sleep(5.0)
    return "timeout", None, [], []


def active_next_hop(sk_s1, sk_s2):
    """Próximo salto do caminho ativo: qual porta de s0 carrega tráfego."""
    a, b = sk_s1.latest, sk_s2.latest
    if a is None or b is None:
        return None
    # amostras recentes (~10 s) dos dois samplers
    now = time.time()
    def rate(sk):
        pts = [(t, v) for t, v in load_series(sk.path) if t >= now - 10]
        return (pts[-1][1] - pts[0][1]) / (pts[-1][0] - pts[0][0]) \
            if len(pts) >= 2 else 0.0
    r1, r2 = rate(sk_s1), rate(sk_s2)
    if r1 > r2:
        return "s1"
    if r2 > r1:
        return "s2"
    return None


def run_phase(res_dir):
    out = {"t_phase0": ts()}
    samplers = []
    iperf = None
    tc_on = False
    try:
        out["verify"] = verify()
        print(f"[08] verify: {out['verify']}", flush=True)
        if not out["verify"]["ok"]:
            out["aborted"] = f"verificação prévia falhou: {out['verify']}"
            return out

        # precondição (aprovada): hosts descobertos pelo ONOS, FORA da
        # medição (hosts_discovery_wait_s não entra em nenhum intervalo).
        # Gatilho ARP ÚNICO aos ~10 s: pings curtos cl0->ds0 e ds0->cl0
        # (falham sem fluxos, mas geram os ARPs que o ONOS precisa para
        # descobrir os hosts); terminam antes do iperf do experimento.
        t_hosts0 = ts()
        arp_triggered = False
        ips = set()
        deadline = time.time() + 120
        while time.time() < deadline:
            hosts = onos_get("/hosts").get("hosts", [])
            ips = {ip for h in hosts for ip in h.get("ipAddresses", [])}
            if {"192.168.0.1", "192.168.0.2"} <= ips:
                break
            if not arp_triggered and time.time() - t_hosts0 >= 10:
                docker("exec", "cl0", "ping", "-c", "2", "-W", "1",
                       "192.168.0.1", timeout=10)
                docker("exec", "ds0", "ping", "-c", "2", "-W", "1",
                       "192.168.0.2", timeout=10)
                arp_triggered = True
                out["arp_trigger_pings"] = {"t": ts(), "feito": True}
            time.sleep(2.0)
        out["hosts_discovery_wait_s"] = round(ts() - t_hosts0, 1)
        out["hosts_vistos"] = sorted(ips)
        if not {"192.168.0.1", "192.168.0.2"} <= ips:
            out["aborted"] = "hosts 192.168.0.1/.2 não descobertos em 120 s"
            hosts = onos_get("/hosts").get("hosts", [])
            links = onos_get("/links")["links"]
            devices = onos_get("/devices")["devices"]
            out["onos_state_abort"] = {
                "hosts": [h.get("ipAddresses") for h in hosts],
                "n_links_active": sum(1 for l in links
                                      if l.get("state") == "ACTIVE"),
                "devices": [(d["id"], d.get("available")) for d in devices]}
            print(f"[08] ABORTO hosts não descobertos: "
                  f"hosts={out['onos_state_abort']['hosts']} "
                  f"links_ativos={out['onos_state_abort']['n_links_active']} "
                  f"devices={out['onos_state_abort']['devices']}", flush=True)
            return out
        print(f"[08] hosts descobertos em {out['hosts_discovery_wait_s']}s "
              f"(gatilho ARP={'sim' if arp_triggered else 'não'})", flush=True)

        # (c) descoberta de NÓS que o deployer usa (ovs-vsctl por switch,
        # o mesmo comando do _discover_device_map dele): os 4 descs
        # resolvidos antes do restart — fora da medição
        t_nodes0 = ts()
        deadline = time.time() + 60
        descs = {}
        while time.time() < deadline:
            descs = {}
            for sw in ("s0", "s1", "s2", "s3"):
                r = docker("exec", sw, "ovs-vsctl", "get", "bridge", sw,
                           "other-config:dp-desc", timeout=15)
                descs[sw] = (r.stdout.strip().strip('"')
                             if r.returncode == 0 else "")
            if all(descs.values()):
                break
            time.sleep(2.0)
        out["node_desc_wait_s"] = round(ts() - t_nodes0, 1)
        out["node_descs"] = descs
        if not all(descs.values()):
            out["aborted"] = f"descoberta de nós incompleta: {descs}"
            return out
        print(f"[08] descs de nós resolvidos em {out['node_desc_wait_s']}s: "
              f"{descs}", flush=True)

        # (d) o netgraph do deployer é um snapshot do BOOT (app.py:40 ->
        # make_network_graph -> _devices/_hosts, sem atualização por
        # intent): se a descoberta não terminara no boot, nós/hosts
        # faltam para sempre. Reinicia o contêiner UMA vez APÓS as
        # descobertas (procedimento de bring-up, sem mudança de código;
        # um restart por bring-up, sem loops). O primeiro deploy do
        # piloto é a verificação do grafo (estados com 4 nós, 3 tentativas).
        t_rst = ts()
        docker("restart", "deployer", timeout=60)
        deadline = time.time() + 60
        up = False
        while time.time() < deadline:
            try:
                if requests.get(f"{DEPLOYER}/", timeout=5).status_code == 200:
                    up = True
                    break
            except Exception:
                pass
            time.sleep(2.0)
        out["deployer_restart_s"] = round(ts() - t_rst, 1)
        out["deployer_up_apos_restart"] = up
        if not up:
            out["aborted"] = "deployer não respondeu após restart (60 s)"
            return out
        print(f"[08] deployer reiniciado em {out['deployer_restart_s']}s "
              "(snapshot do netgraph pós-descoberta)", flush=True)

        sk1 = Sampler("s0s1", os.path.join(res_dir, "kernel_s0s1.log"))
        sk2 = Sampler("s0s2", os.path.join(res_dir, "kernel_s0s2.log"))
        sk1.start(); sk2.start()
        samplers = [sk1, sk2]
        docker("exec", "ds0", "iperf3", "-s", "-D")
        iperf = subprocess.Popen(
            ["docker", "exec", "cl0", "iperf3", "-u", "-b", f"{IPERF_M}M",
             "-l", "1400", "-t", "1800", "-c", "192.168.0.1"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # --- piloto: deploy da intenção (repetição 1 se passar) ---
        pre_flows = flows_snapshot()
        out["pre_flows_count"] = flows_count(pre_flows)
        out["deploys"] = []
        dep, classif = deploy_until_valid(out)
        out["deploy_attempts_total"] = len(out["deploys"])
        print(f"[08] deploy: classif={classif} "
              f"estados={dep.get('estados')}", flush=True)
        estados = dep.get("estados") or []
        faltam = sorted(REQUIRED_STATES - set(estados))
        if classif == "ok":
            out["alt_path_available"] = True
        elif classif == "falha_outra":
            out["aborted"] = (f"piloto: deploy falhou (não é descoberta de "
                              f"nó): {dep.get('falhou')}")
            return out
        elif dep.get("falhou") or "SP" in faltam:
            out["aborted"] = ("piloto: nó fonte SP ausente ou deploy "
                              f"inválido após {out['deploy_attempts_total']} "
                              "tentativas — não pode prosseguir")
            return out
        else:
            # esgotou tentativas com SP presente mas RJ ausente
            out["alt_path_available"] = False
            out["caminho_alternativo_ausente"] = (
                f"nós ausentes nos estados após "
                f"{out['deploy_attempts_total']} deploys: {faltam} — perna "
                "de reação não afirmará troca de caminho")
            print(f"[08] AVISO: {out['caminho_alternativo_ausente']}",
                  flush=True)
        out["deploy_ativo"] = dep
        out["t_intent"] = dep["t_intent"]
        out["t_path_computed"] = dep["t_path_computed"]
        out["t_supervise_start"] = dep["t_notify"]
        # fluxos instalados: poll 1 s até o snapshot mudar
        t_flows = None
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = flows_snapshot()
            if flows_count(cur) != out["pre_flows_count"]:
                t_flows = ts()
                out["post_deploy_flows_count"] = flows_count(cur)
                break
            time.sleep(1.0)
        out["t_flows_installed"] = t_flows
        # tráfego ponta a ponta: kernel sobe numa das portas
        time.sleep(12)
        hop = active_next_hop(sk1, sk2)
        out["active_next_hop_pilot"] = hop
        if hop is None:
            out["aborted"] = "piloto: tráfego não fluiu ponta a ponta"
            return out
        print(f"[08] piloto: deploy OK, caminho ativo via {hop}", flush=True)

        # --- aquecimento do KPI de vazão (comportamento MEDIDO) + controle
        # pós-aquecimento: CRITICALs no aquecimento são esperados e
        # registrados; CRITICAL DEPOIS é falso positivo real (para o piloto)
        t_notify0 = out["t_supervise_start"]
        wstatus, t_norm, crits, recalcs = wait_vazao_normal(
            t_notify0, timeout=180)
        out["warmups"] = [{
            "path_source": "deploy_inicial", "t_notify": t_notify0,
            "status": wstatus, "t_normal": t_norm,
            "vazao_warmup_s": (round(t_norm - t_notify0, 1)
                               if t_norm else None),
            "criticals_aquecimento": [(round(t - t_notify0, 1), b[:140])
                                      for t, b in crits],
            "recalcs_espurios_s": [round(t - t_notify0, 1)
                                   for t in recalcs]}]
        if wstatus == "timeout":
            out["aborted"] = ("precondição: KPI de vazão preso em CRITICAL "
                              "(série presente com valor ~0 — a porta lida "
                              "não é a do servidor nesta subida; loop de "
                              "recálculo) — re-subida declarada")
            return out
        if wstatus == "inerte":
            print("[08] KPI de vazão INERTE nesta subida (série da porta "
                  "do servidor ausente — loteria de cobertura); KPI de RTT "
                  "avaliado Normal; seguindo sem aquecimento", flush=True)
        else:
            print(f"[08] aquecimento do KPI: "
                  f"{out['warmups'][0]['vazao_warmup_s']}s, "
                  f"{len(crits)} CRITICAL(s) de aquecimento, "
                  f"{len(recalcs)} recálculo(s) espúrio(s)", flush=True)
        requests.post(f"{SUPERVISOR}/metrics/reset", timeout=10)
        t_ctrl0 = ts()
        time.sleep(CONTROL_S)
        ctrl_logs = logs_query(t_ctrl0, ts() + 2, service="supervisor")
        out["control"] = {
            "n_ciclos_kpi": sum(1 for r in ctrl_logs
                                if "delay=" in r["Body"]),
            "falsos_positivos": sum(1 for r in ctrl_logs
                                    if "health CRITICAL" in r["Body"]),
            "drift_detected_apos": sup_metrics().get("drift_detected"),
        }
        print(f"[08] controle pós-aquecimento: {out['control']}", flush=True)
        if out["control"]["falsos_positivos"] > 0:
            out["aborted"] = ("piloto: falso positivo REAL pós-aquecimento "
                              f"({out['control']})")
            return out

        # --- repetições (rep 1 = piloto completo) ---
        # watchdog: orçamento estendido ~35 min; (a) N=2 completos, (b) rep 3
        BUDGET_S = 2100
        REP_COST_S = 800  # detecção ~315 + reação ~90 + aquecimentos ~2×130
        out["reps"] = []
        n_planned = N_REPS + 1  # prioridade: 2 completos; 3º se couber
        for rep in range(1, n_planned + 1):
            elapsed = time.time() - out["t_phase0"]
            if rep > N_REPS and elapsed + REP_COST_S > BUDGET_S:
                out["rep_extra_pulada"] = (
                    f"rep {rep} pulada: orçamento (decorrido {elapsed:.0f}s)")
                print(f"[08] {out['rep_extra_pulada']}", flush=True)
                break
            if rep <= N_REPS and elapsed + REP_COST_S > BUDGET_S:
                out["aborted"] = (f"orçamento estendido excedido antes da "
                                  f"rep {rep} (decorrido {elapsed:.0f}s)")
                return out
            # alvo da injeção: par que o KPI soma — aresta com ES no path
            # notificado, NA DIREÇÃO LISTADA (kernel = cross-check do meio)
            last_dep = out.get("deploy_ativo") or out["deploys"][-1]
            estados, path = last_dep.get("estados"), last_dep.get("path")
            hop_kernel = active_next_hop(sk1, sk2)
            tgt = injection_target_from_path(estados, path)
            if tgt:
                inj_container, dst_container, via_container = tgt
            else:
                inj_container = dst_container = via_container = hop_kernel
            if inj_container is None or dst_container is None:
                out["aborted"] = f"rep {rep}: contêiner de injeção indefinido"
                return out
            if hop_kernel is not None and via_container != hop_kernel:
                out["reps"].append({"rep": rep,
                                    "divergencia_caminho_kernel": (
                                        f"path diz via {via_container}, "
                                        f"kernel diz {hop_kernel}")})
                out["aborted"] = f"rep {rep}: divergência path/kernel"
                print(f"[08] rep {rep}: ABORTO — path via "
                      f"{via_container}, kernel via {hop_kernel}",
                      flush=True)
                return out
            target_ip = container_ip(dst_container)
            pre = {
                "via_container": via_container,
                "inj_container": inj_container, "target_ip": target_ip,
                "fase_grid_amostra": grid_phase(
                    "sdn.port.throughput", "otel_metrics_gauge", ts()),
                "fase_grid_export": grid_phase(
                    "sdn.port.bytes", "otel_metrics_sum", ts()),
            }
            t_inj = ts()
            ok_tc = tc_apply_base(inj_container, target_ip) \
                and tc_set_delay(inj_container, NETEM_MS)
            tc_on = True
            pre["t_inj"] = t_inj
            pre["tc_ok"] = ok_tc
            if not ok_tc:
                out["aborted"] = f"rep {rep}: tc falhou"
                return out
            rdeg = requests.post(f"{SUPERVISOR}/metrics/degrade",
                                 json={"ts": t_inj}, timeout=10)
            pre["degrade_post_ok"] = rdeg.status_code == 200
            age_last = grid_phase("sdn.port.throughput",
                                  "otel_metrics_gauge", t_inj)
            pre["idade_sonda_mais_antiga_s"] = (
                round(295 + (age_last or 0), 1) if age_last is not None
                else None)
            print(f"[08] rep {rep}: injeção +{NETEM_MS} ms no par "
                  f"({inj_container}->{dst_container}) via {via_container} "
                  f"(t_inj={t_inj:.1f}, fase amostra={age_last}s)",
                  flush=True)

            # vigiar até a detecção — a detecção da NOSSA degradação é o
            # CRITICAL do KPI de RTT (CRITICALs de Vazao, se houver, ficam
            # registrados nos warm-ups, não contam como detecção)
            got = wait_for_log(
                lambda row: row["svc"] == "supervisor"
                and "health CRITICAL" in row["Body"]
                and "RTT_ms" in row["Body"],
                t_inj - 2, DETECT_TIMEOUT_S, poll=5.0)
            rep_data = {"rep": rep, **pre}
            if got is None:
                rep_data["deteccao"] = None
                rep_data["nota"] = (f"não detectou em {DETECT_TIMEOUT_S} s")
                print(f"[08] rep {rep}: NÃO detectou", flush=True)
            else:
                rep_data["t_detect_log"] = got[0]
                m = sup_metrics()
                rep_data["detection_time_s_metric"] = m.get("detection_time_s")
                rep_data["drift_detected"] = m.get("drift_detected")
                print(f"[08] rep {rep}: detecção no log "
                      f"{got[0]-t_inj:.1f}s após injeção "
                      f"(métrica {m.get('detection_time_s')})", flush=True)

                # reação: recálculo -> fluxos -> migração -> notificação
                got2 = wait_for_log(
                    lambda row: row["svc"] == "deployer"
                    and row["attrs"].get("event_type") == "intent_recalculate",
                    t_inj - 2, REACT_TIMEOUT_S, poll=3.0)
                rep_data["t_recalc"] = got2[0] if got2 else None
                if got2:
                    rep_data["recalculate_time_s"] = (
                        got2[1]["attrs"].get("recalculate_time_s"))
                pre_react = flows_snapshot()
                t_newflows = None
                deadline = time.time() + REACT_TIMEOUT_S
                while time.time() < deadline:
                    cur = flows_snapshot()
                    if flows_count(cur) != flows_count(pre_react):
                        t_newflows = ts()
                        break
                    time.sleep(1.0)
                rep_data["t_newflows"] = t_newflows
                rep_data["flows_antes_depois"] = {
                    "antes": flows_count(pre_react),
                    "depois": flows_count(flows_snapshot())}
                got3 = wait_for_log(
                    lambda row: row["svc"] == "supervisor"
                    and "New path received" in row["Body"],
                    (got2[0] if got2 else t_inj) - 2, REACT_TIMEOUT_S,
                    poll=3.0)
                rep_data["t_novo_caminho_notificado"] = got3[0] if got3 \
                    else None
            out["reps"].append(rep_data)

            # aquecimento pós-reação (novo caminho da reação): CRITICAL de
            # aquecimento e recálculo espúrio ~65 s depois — eventos
            # SEPARADOS da rep, medidos (comportamento do componente)
            if rep_data.get("t_novo_caminho_notificado"):
                t_novo = rep_data["t_novo_caminho_notificado"]
                wstatus_r, t_norm_r, crits_r, recalcs_r = wait_vazao_normal(
                    t_novo, timeout=180)
                rep_data["pos_reacao"] = {
                    "status": wstatus_r,
                    "vazao_warmup_s": (round(t_norm_r - t_novo, 1)
                                       if t_norm_r else None),
                    "criticals_aquecimento": [
                        (round(t - t_novo, 1), b[:140]) for t, b in crits_r],
                    "recalcs_espurios_s": [round(t - t_novo, 1)
                                           for t in recalcs_r]}
                if wstatus_r == "timeout":
                    out["aborted"] = ("aquecimento pós-reação sem Normal nem "
                                      "série em 180 s")
                    return out
                print(f"[08] rep {rep}: aquecimento pós-reação "
                      f"status={wstatus_r}, "
                      f"{rep_data['pos_reacao']['vazao_warmup_s']}s, "
                      f"{len(crits_r)} CRITICAL(s), "
                      f"{len(recalcs_r)} recálculo(s) espúrio(s)",
                      flush=True)
            # limpeza: remover netem e restaurar (re-deploy) p/ próxima rep
            tc_remove(inj_container)
            tc_on = False
            rep_data["tc_show_after_removal"] = tc_show(inj_container)
            if rep < n_planned:
                time.sleep(30)  # mínimo cai rápido (~9 s, exp. 04) + assentar
                dep, classif = deploy_until_valid(out)
                out["deploy_attempts_total"] = len(out["deploys"])
                if classif == "ok":
                    out["deploy_ativo"] = dep
                    print(f"[08] re-deploy pós-rep {rep}: estados="
                          f"{dep.get('estados')}", flush=True)
                else:
                    print(f"[08] re-deploy pós-rep {rep} sem deploy válido "
                          f"({classif}) — encerrando reps (dados mantidos)",
                          flush=True)
                    out["redeploy_pos_rep_falhou"] = {
                        "rep": rep, "classif": classif,
                        "falhou": dep.get("falhou")}
                    break
                # aquecimento do caminho restaurado + controle curto antes
                # da próxima injeção (aprovado); tempos registrados
                t_notify2 = dep["t_notify"]
                wstatus2, t_norm2, crits2, recalcs2 = wait_vazao_normal(
                    t_notify2, timeout=180)
                out["warmups"].append({
                    "path_source": f"redeploy_pos_rep_{rep}",
                    "t_notify": t_notify2, "status": wstatus2,
                    "t_normal": t_norm2,
                    "vazao_warmup_s": (round(t_norm2 - t_notify2, 1)
                                       if t_norm2 else None),
                    "criticals_aquecimento": [
                        (round(t - t_notify2, 1), b[:140])
                        for t, b in crits2],
                    "recalcs_espurios_s": [round(t - t_notify2, 1)
                                            for t in recalcs2]})
                if wstatus2 == "timeout":
                    out["aborted"] = ("aquecimento do re-deploy sem Normal "
                                      "nem série em 180 s")
                    return out
                print(f"[08] aquecimento do re-deploy: status={wstatus2}, "
                      f"{out['warmups'][-1]['vazao_warmup_s']}s, "
                      f"{len(crits2)} CRITICAL(s) de aquecimento", flush=True)
                t_ctrl0 = ts()
                time.sleep(CONTROL_S)
                ctrl_logs = logs_query(t_ctrl0, ts() + 2,
                                       service="supervisor")
                ctrl = {
                    "n_ciclos_kpi": sum(1 for r in ctrl_logs
                                        if "delay=" in r["Body"]),
                    "falsos_positivos": sum(
                        1 for r in ctrl_logs
                        if "health CRITICAL" in r["Body"])}
                out.setdefault("controles_pre_rep", []).append(
                    {"antes_da_rep": rep + 1, **ctrl})
                print(f"[08] controle pré-rep {rep+1}: {ctrl}", flush=True)
                if ctrl["falsos_positivos"] > 0:
                    out["aborted"] = (f"falso positivo REAL no controle "
                                      f"pré-rep {rep+1}: {ctrl}")
                    return out
        out["t_measure_end"] = ts()

        # --- captura DENTRO do fixture (antes do teardown) ---
        t0 = int(out["t_intent"]) - 5
        t1 = int(out["t_measure_end"]) + 5
        out["otel_logs"] = logs_query(t0 - 400, t1)
        lat = ch_query(
            "SELECT toUnixTimestamp(TimeUnix) AS t, "
            "Attributes['src_device'] AS src, Attributes['dst_device'] AS dst, "
            "Value AS v FROM otel_metrics_gauge "
            "WHERE MetricName = 'sdn.link.latency' "
            f"AND TimeUnix >= toDateTime64({t0 - 400}, 9) "
            f"AND TimeUnix <= toDateTime64({t1}, 9) ORDER BY t")
        out["latency_rows"] = lat
        tp = ch_query(
            "SELECT toUnixTimestamp(TimeUnix) AS t, Value AS v "
            "FROM otel_metrics_gauge WHERE MetricName = 'sdn.port.throughput' "
            f"AND Attributes['device_id'] = '{DEV_S0}' "
            f"AND TimeUnix >= toDateTime64({t0 - 400}, 9) "
            f"AND TimeUnix <= toDateTime64({t1}, 9) ORDER BY t")
        out["throughput_rows"] = tp
        out["final_flows_count"] = flows_count(flows_snapshot())
        out["sup_metrics_final"] = sup_metrics()
        print(f"[08] captura: {len(out['otel_logs'])} logs, "
              f"{len(lat)} linhas de latência", flush=True)
        return out
    finally:
        if tc_on:
            tc_remove("s0")
            tc_remove("s1")
            tc_remove("s2")
            tc_remove("s3")
        out["tc_show_final"] = tc_show("s1") + " | " + tc_show("s2")
        # captura de diagnóstico mesmo em aborto (antes do teardown):
        # logs recentes + séries de latência — sem isso a evidência se
        # perde na desmontagem do fixture
        try:
            if "otel_logs" not in out:
                now = int(time.time())
                out["otel_logs_abort"] = logs_query(now - 900, now + 5)
                out["latency_rows_abort"] = ch_query(
                    "SELECT toUnixTimestamp(TimeUnix) AS t, "
                    "Attributes['src_device'] AS src, "
                    "Attributes['dst_device'] AS dst, Value AS v "
                    "FROM otel_metrics_gauge "
                    "WHERE MetricName = 'sdn.link.latency' "
                    f"AND TimeUnix >= toDateTime64({now - 900}, 9) "
                    f"AND TimeUnix <= toDateTime64({now + 5}, 9) ORDER BY t")
                print(f"[08] captura de aborto: "
                      f"{len(out['otel_logs_abort'])} logs", flush=True)
        except Exception as e:
            print(f"[08] captura de aborto falhou: {e}", flush=True)
        if iperf:
            try:
                iperf.terminate()
            except Exception:
                pass
        docker("exec", "cl0", "pkill", "-INT", "iperf3")
        docker("exec", "ds0", "pkill", "iperf3")
        for s in samplers:
            try:
                s.stop()
            except Exception as e:
                print(f"[08] erro ao parar sampler: {e}", flush=True)
        print(f"[08] finally: netem removido; tc show: "
              f"{out['tc_show_final'][:80]}", flush=True)


# --- análise ----------------------------------------------------------------

def median(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else None


def first_rise(series, t_after, threshold):
    for (t1, v1), (t2, v2) in zip(series, series[1:]):
        if t2 >= t_after and v2 - v1 > threshold:
            return t2
    return None


def kernel_series(res_dir, iface):
    return load_series(os.path.join(res_dir, f"kernel_{iface}.log"))


DEV_BY_CONTAINER = {"s0": "of:0000000000000001",
                     "s1": "of:0000000000000002",
                     "s2": "of:0000000000000003",
                     "s3": "of:0000000000000004"}
DELAY_RE = re.compile(r"delay=([\d.]+)")


def analyze(res_dir, res):
    k1 = kernel_series(res_dir, "s0s1")
    k2 = kernel_series(res_dir, "s0s2")
    kpi_lines = sorted(
        (int(r["tms"]) / 1000.0, r["Body"])
        for r in (res.get("otel_logs") or res.get("otel_logs_abort") or [])
        if r["svc"] == "supervisor" and "delay=" in r["Body"])
    for rep in res.get("reps", []):
        if "t_inj" not in rep:
            continue
        t_inj = rep["t_inj"]
        inj = rep["inj_container"]
        via = rep.get("via_container") or inj
        # par degradado: (contêiner do meio -> ES); dst = IP de s0
        src_dev = DEV_BY_CONTAINER[inj]
        pair = [(int(float(r["t"])), float(r["v"]))
                for r in res["latency_rows"]
                if r["src"] == src_dev and r["dst"] == rep["target_ip"]]
        base = [v for t, v in pair if t <= t_inj][-8:]
        base_med = median(base) if base else None
        thr = (base_med + NETEM_MS / 2) if base_med is not None else None
        first_ref = next((t for t, v in pair
                          if t >= t_inj and thr and v > thr), None)
        rep["baseline_par_mediana_ms"] = round(base_med, 3) if base_med \
            else None
        rep["t_primeiro_valor_refletindo"] = first_ref
        rep["d_refletindo_s"] = round(first_ref - t_inj, 1) if first_ref \
            else None
        # KPI por ciclo na janela da rep (subida visível) + ciclo medido
        win = [(t, b) for t, b in kpi_lines
               if t_inj - 20 <= t <= t_inj + 450]
        rep["kpi_delay_por_ciclo"] = [
            (round(t - t_inj, 1), float(DELAY_RE.search(b).group(1)))
            for t, b in win if DELAY_RE.search(b)]
        gaps = [b_t - a_t for (a_t, _), (b_t, _) in zip(win, win[1:])]
        rep["ciclo_supervisor_s"] = {
            "mediana": round(median(gaps), 1) if gaps else None,
            "min": round(min(gaps), 1) if gaps else None,
            "max": round(max(gaps), 1) if gaps else None,
            "n": len(win)}
        # detecção: log vs métrica vs tc
        rep["d_detect_log_s"] = (round(rep["t_detect_log"] - t_inj, 1)
                                 if rep.get("t_detect_log") else None)
        rep["d_detection_metric_s"] = rep.get("detection_time_s_metric")
        rep["divergencia_log_vs_metrica_s"] = (
            round(rep["d_detect_log_s"] - rep["d_detection_metric_s"], 1)
            if rep.get("d_detect_log_s") is not None
            and rep.get("d_detection_metric_s") is not None else None)
        # reação
        rep["d_recalc_s"] = (round(rep["t_recalc"] - t_inj, 1)
                             if rep.get("t_recalc") else None)
        rep["d_newflows_s"] = (round(rep["t_newflows"] - t_inj, 1)
                               if rep.get("t_newflows") else None)
        # migração do tráfego: a OUTRA porta de s0 sobe após a detecção
        # (a chave é o nó VIA do caminho, não a origem da sonda)
        other = k2 if via == "s1" else k1
        active = k1 if via == "s1" else k2
        t_det = rep.get("t_detect_log") or t_inj
        move = first_rise(other, t_det, 1_000_000)
        stop = None
        for (t1, v1), (t2, v2) in zip(active, active[1:]):
            if t2 >= t_det and t2 - t1 > 3 and v2 == v1:
                stop = t2
                break
        rep["t_trafego_migrou"] = move
        rep["d_migracao_s"] = round(move - t_inj, 1) if move else None
        rep["porta_ativa_parou_s"] = (round(stop - t_inj, 1) if stop
                                      else None)
        # caminho mudou: evidência REAL = migração kernel + notify de novo
        # caminho após a detecção (o check por CONTAGEM de fluxos é
        # insensível: remove+instala mantém a contagem, e o snapshot
        # 'antes' já era pós-troca — declarado)
        t_det2 = rep.get("t_detect_log")
        notify_pos = None
        for r in (res.get("otel_logs") or res.get("otel_logs_abort") or []):
            if r["svc"] == "supervisor" and "New path received" in r["Body"]:
                t_ln = int(r["tms"]) / 1000.0
                if t_det2 and t_det2 <= t_ln <= t_det2 + 120:
                    notify_pos = (round(t_ln - t_inj, 1),
                                  r["Body"][:140])
                    break
        rep["notify_pos_reacao"] = notify_pos
        # recálculo bem-sucedido vs tentativa falhada (rep 2: 1º falhou
        # 500 — 'SP' is not in list, log do deployer; o notify do novo
        # caminho marca o bem-sucedido)
        notify_rel = notify_pos[0] if notify_pos else None
        d_recalc = rep.get("d_recalc_s")
        if notify_rel is not None and d_recalc is not None \
                and notify_rel - d_recalc > 5:
            rep["recalc_falhou_antes"] = True
            rep["d_recalc_falhou_s"] = d_recalc
            rep["d_recalc_ok_s"] = notify_rel
        else:
            rep["recalc_falhou_antes"] = False
            rep["d_recalc_ok_s"] = d_recalc
        rep["caminho_mudou"] = bool(move) and notify_pos is not None
        if rep.get("t_detect_log") and not rep["caminho_mudou"]:
            rep["nota_reacao"] = ("detectou e solicitou recálculo, mas o "
                                  "caminho não mudou (evidências: fluxos "
                                  f"{rep.get('flows_antes_depois')}, "
                                  "contadores kernel sem migração)")
    # veredito da hipótese
    dds = [r["d_detect_log_s"] for r in res.get("reps", [])
           if r.get("d_detect_log_s") is not None]
    if not dds:
        res["veredito_hipotese"] = "sem detecções — hipótese não testada"
    elif all(290 <= d <= 340 for d in dds):
        res["veredito_hipotese"] = ("detecção consistente com a hipótese "
                                    "revista: inércia do mínimo (~300 s) + "
                                    "um ciclo (~13 s) + processamento")
    else:
        res["veredito_hipotese"] = (f"detecção {dds} s fora do previsto "
                                    "(~300-320 s) — parte da hipótese "
                                    "revista refutada")


def run_test():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== 08: ciclo fechado ===", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[08] tentativa {attempt}/{MAX_ATTEMPTS}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[08] scenario pronto: {s.num_devices} devices", flush=True)
            try:
                res = run_phase(RESULTS_DIR)
            except Exception as e:
                import traceback
                res = {"aborted": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-2000:]}
                print(f"[08] ERRO: {res['aborted']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["attempt"] = attempt
            res["meta"]["retries_declarados"] = attempt - 1
            if res.get("aborted") and attempt < MAX_ATTEMPTS \
                    and ("verificação prévia" in str(res.get("aborted"))
                         or "precondição" in str(res.get("aborted"))):
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[08] abortou ({res['aborted']}) — re-subindo",
                      flush=True)
                continue
            if not res.get("aborted"):
                analyze(RESULTS_DIR, res)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[08] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted"):
        print("run abortado — sem plot")
        return
    reps = s.get("reps", [])
    if not reps:
        print("sem repetições — sem plot")
        return

    def _fig_text_overlaps(fig, name, max_print=10):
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

    # figura (2 painéis): escala completa (a inércia é >95% do ciclo) +
    # ampliação da reação; segmentos empilhados por rep; UMA linha de
    # decomposição por rep sob a barra (números do summary)
    fig, (ax_full, ax_zoom) = plt.subplots(
        2, 1, figsize=(6.3, 5.2), layout="constrained",
        gridspec_kw={"height_ratios": [1.25, 1.0]})
    seg_defs = [
        ("inércia da janela de mínimo", "#BDBDBD"),
        ("até a detecção", "#2E7D32"),
        ("recálculo e instalação", "#E65100"),
        ("até a migração do tráfego", "#1565C0"),
    ]

    def pt(v):
        return f"{v:.1f}".replace(".", ",")

    cross_labeled = False
    for i, rep in enumerate(reps):
        y = len(reps) - i  # rep 1 em cima
        t_ref = rep.get("d_refletindo_s")
        t_det = rep.get("d_detect_log_s")
        t_rck = rep.get("d_recalc_ok_s")
        t_mig = rep.get("d_migracao_s")
        if None in (t_ref, t_det, t_rck, t_mig):
            print(f"  [aviso] rep {rep['rep']}: eventos incompletos")
            continue
        bounds = [0, t_ref, t_det, t_rck, max(t_mig, t_rck)]
        for ax in (ax_full, ax_zoom):
            for j, (label, color) in enumerate(seg_defs):
                x0, x1 = bounds[j], bounds[j + 1]
                if x1 > x0:
                    ax.barh(y, x1 - x0, left=x0, height=0.34,
                            color=color, zorder=2, linewidth=0,
                            label=label if (ax is ax_full and i == 0)
                            else None)
            if ax is ax_full:  # a estrela (t=0) só existe na escala completa
                ax.scatter([0], [y], marker="*", s=80, color="black",
                           zorder=5,
                           label="degradação injetada" if i == 0 else None)
            if rep.get("recalc_falhou_antes"):
                ax.scatter([rep["d_recalc_falhou_s"]], [y], marker="x",
                           s=70, color="#B71C1C", zorder=5,
                           label=("recálculo com falha (HTTP 500)"
                                  if (ax is ax_full and not cross_labeled)
                                  else None))
                if ax is ax_full:
                    cross_labeled = True
            ax.scatter([t_rck], [y], marker="^", s=60, color="#6A1B9A",
                       zorder=5,
                       label="recálculo bem-sucedido"
                       if (ax is ax_full and i == 0) else None)
        # UMA linha de decomposição por rep, sob a barra (painel completo)
        seg4 = t_mig - t_rck
        s4 = pt(seg4) if seg4 > 0 else f"≤{pt(abs(seg4))}"
        ax_full.annotate(
            f"{t_ref:.0f} s + {pt(t_det - t_ref)} s + "
            f"{pt(t_rck - t_det)} s + {s4} s = {pt(t_mig)} s",
            (0.01, y - 0.34), xycoords=("axes fraction", "data"),
            fontsize=9, ha="left", va="top", color="black", zorder=4)
    for ax in (ax_full, ax_zoom):
        ax.set_ylim(-0.55, len(reps) + 0.55)
        ax.tick_params(labelsize=9)
    ax_full.set_yticks([len(reps) - i for i in range(len(reps))])
    ax_full.set_yticklabels([f"rep {r['rep']}" for r in reps], fontsize=9)
    ax_zoom.set_yticks([])
    x_max = max(r.get("d_migracao_s") or 0 for r in reps)
    ax_full.set_xlim(-15, x_max + 25)
    ax_zoom.set_xlim(295, 355)
    ax_full.set_title("Ciclo fechado por repetição: da degradação "
                      "injetada à migração do tráfego", fontsize=9)
    ax_zoom.set_xlabel("tempo desde a degradação injetada (s)",
                       fontsize=9)
    ax_zoom.set_title("ampliação da reação", fontsize=9)
    fig.legend(loc="outside lower center", ncols=2, fontsize=9,
               framealpha=0.9)
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "08_closed_loop")
    for ext in ("png", "pdf"):
        fig.savefig(f"{base}.{ext}", dpi=300)
        print(f"Chart saved: {base}.{ext}")
    n = sum(len(a.collections) + len(a.lines) + len(a.patches)
            for a in fig.axes)
    print(f"  [artistas] 08: {n} (collections+lines+patches)")
    if n == 0:
        raise RuntimeError("08: axes sem dados")
    # data check: marcadores (PathCollection) dentro dos limites, por axes
    from matplotlib.collections import PathCollection
    for ax in fig.axes:
        x0, x1 = ax.get_xlim()
        y0, y1 = ax.get_ylim()
        for coll in ax.collections:
            if not isinstance(coll, PathCollection):
                continue
            for off in coll.get_offsets():
                if not (x0 <= off[0] <= x1 and y0 <= off[1] <= y1):
                    raise RuntimeError("08: marcador fora dos limites")
    _fig_text_overlaps(fig, "08")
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
        print(f"[08] reanalisado -> {RESULTS_DIR}/summary.json")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 08_closed_loop.py --run | --plot")
