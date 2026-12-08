"""
E2: Custo da cadeia de coleta por intervalo de amostragem gNMI (Kafka direct)

Condições: intervalo de amostra gNMI 5, 1, 10 e NOVAMENTE 5 s (a repetição
do 5 s estima o ruído entre janelas). Única variável: env
GNMI_SAMPLE_INTERVAL_NS do COLETOR (container recriado com o mesmo config +
override; zero mudança de código; restaurado no finally via
`docker compose up -d --force-recreate collector`). Por condição: warm-up
45 s + janela 150 s, com iperf3 UDP 20 Mbit/s CONTÍNUO (fluxos manuais,
caminho do E1) durante toda a fase — o custo em IDLE não é medido (declarado).

Medições por container (collector, otel-collector, kafka, clickhouse, c1):
  - CPU: docker stats --stream (~4 amostras/s EM RAJADAS — declarado);
    primária = média das amostras por bucket de 5 s -> média das buckets
    (custo total); mediana + IIQ das amostras brutas.
  - Memória: início->fim da janela + média.
  - ClickHouse: delta de system.parts (ativas) bytes_on_disk e
    data_uncompressed_bytes por janela (em vez de du).
  - Kafka: delta de end-offsets por tópico × tamanho médio da mensagem
    (bytes em disco ÷ mensagens; descoberto em runtime).
  - Ingestão: rows/s por tabela e fração de valores NOVOS vs repetidos em
    sdn.port.bytes (mudança de valor entre exports consecutivos da mesma
    série) por condição; bytes e rows por série por HORA (medido).

Verificação: 4 devices / 8 links / cobertura de séries com tráfego ANTES do
run (pilot de 20 s; retry de bring-up declarado) e cobertura re-checada no
fim de cada janela. Escalabilidade FORA DO ESCOPO (4 dispositivos em 1 host).

Run:  sudo ../../venv/bin/python3 E2_cost_collection.py --run
Plot: python3 E2_cost_collection.py --plot
Saída: output/results/E2_cost/ + output/E2_cost_collection.{png,pdf}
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
                           "output", "results", "E2_cost")
CONDITIONS_S = [5, 1, 10, 5]     # 5 s repetido p/ ruído entre janelas
WARMUP_S = 45
WINDOW_S = 150
PILOT_S = 20
RATE_M = 20
CONTAINERS = ["collector", "otel-collector", "kafka", "clickhouse", "c1"]
MAX_ATTEMPTS = 3
ONOS = "http://localhost:8181/onos/v1"
ONOS_AUTH = ("onos", "rocks")
DEV_S0 = "of:0000000000000001"


def sh(*args, timeout=90):
    return subprocess.run(list(args), capture_output=True, text=True,
                          timeout=timeout)


def docker(*args, timeout=90):
    return sh("docker", *args, timeout=timeout)


def onos_get(path):
    r = requests.get(f"{ONOS}{path}", auth=ONOS_AUTH, timeout=15)
    r.raise_for_status()
    return r.json()


def ts():
    return round(time.time(), 3)


# ─── docker stats stream (~4 amostras/s por container, em rajadas) ─────────

class StatsSampler(threading.Thread):
    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = path
        self._halt = threading.Event()
        self.proc = None

    def run(self):
        # POLLING com --no-stream a cada ~1 s: re-resolve os NOMES a cada
        # chamada — o stream contínuo para de reportar o coletor depois que
        # ele é recriado entre condições (run 3: collector CPU = None).
        # Cadência efetiva ~0,7-1 amostra/s por container (não ~4/s).
        with open(self.path, "w") as f:
            while not self._halt.is_set():
                try:
                    r = subprocess.run(
                        ["docker", "stats", "--no-stream", "--format",
                         "{{.Name}},{{.CPUPerc}},{{.MemUsage}}",
                         *CONTAINERS],
                        capture_output=True, text=True, timeout=30)
                except Exception:
                    self._halt.wait(1.0)
                    continue
                now = f"{time.time():.3f}"
                for line in (r.stdout or "").splitlines():
                    line = line.strip()
                    if line and "CPU" not in line:
                        f.write(f"{now},{line}\n")
                f.flush()
                self._halt.wait(1.0)

    def stop(self):
        self._halt.set()
        try:
            self.join(timeout=30)
        except Exception:
            pass


def parse_mem(s):
    m = re.match(r"([\d.]+)(GiB|MiB|KiB|B)", s.strip())
    if not m:
        return None
    v = float(m.group(1))
    return v * {"GiB": 1024, "MiB": 1, "KiB": 1 / 1024, "B": 1 / 1048576}[m.group(2)]


def load_stats(path):
    rows = []
    with open(path) as f:
        for line in f:
            p = line.strip().split(",", 3)
            if len(p) != 4:
                continue
            try:
                rows.append((float(p[0]), p[1],
                             float(p[2].rstrip("%")), parse_mem(p[3])))
            except ValueError:
                pass
    return rows


# ─── snapshots ClickHouse / Kafka ───────────────────────────────────────────

def ch_parts():
    rows = ch_query("SELECT sum(bytes_on_disk) AS b, "
                    "sum(data_uncompressed_bytes) AS u "
                    "FROM system.parts WHERE active AND database = 'otel'")
    r = rows[0] if rows else {"b": 0, "u": 0}
    return {"bytes_on_disk": int(r["b"] or 0),
            "data_uncompressed": int(r["u"] or 0)}


def ch_rows():
    out = {}
    for tbl in ("otel_metrics_gauge", "otel_metrics_sum"):
        out[tbl] = int(ch_query(f"SELECT count() AS c FROM otel.{tbl}")[0]["c"])
    return out


def kafka_offsets():
    r = docker("exec", "kafka", "/opt/kafka/bin/kafka-get-offsets.sh",
               "--bootstrap-server", "localhost:9092", "--time", "-1",
               timeout=30)
    if r.returncode != 0:
        r = docker("exec", "kafka", "/opt/kafka/bin/kafka-run-class.sh",
                   "kafka.tools.GetOffsetShell", "--bootstrap-server",
                   "localhost:9092", "--time", "-1", timeout=30)
    tot = {}
    for line in (r.stdout or "").splitlines():
        parts = line.split(":")
        if len(parts) == 3 and parts[2].isdigit():
            tot[parts[0]] = tot.get(parts[0], 0) + int(parts[2])
    return tot


def kafka_topic_bytes():
    """Bytes totais dos tópicos via kafka-log-dirs.sh (JSON).

    Formato real (Kafka 3.x): {"version":1,"brokers":[{"broker":1,
    "logDirs":[{"logDir":"...","partitions":[{"partition":"t-0",
    "size":N,...}]}]}]} — brokers é LISTA (o run 4 caiu assumindo dict).
    Aceita lista ou dict; nunca lança exceção (retorna None).
    """
    try:
        r = docker("exec", "kafka", "/opt/kafka/bin/kafka-log-dirs.sh",
                   "--bootstrap-server", "localhost:9092", "--describe",
                   timeout=30)
        if r.returncode != 0:
            return None
        j = None
        for line in (r.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    j = json.loads(line)
                except ValueError:
                    pass
        if j is None:
            return None
        tot = 0
        brokers = j.get("brokers", [])
        if isinstance(brokers, dict):
            brokers = list(brokers.values())
        for b in brokers:
            dirs = b.get("logDirs", []) if isinstance(b, dict) else []
            if isinstance(dirs, dict):
                dirs = list(dirs.values())
            for d in dirs:
                parts = d.get("partitions", []) if isinstance(d, dict) else []
                if isinstance(parts, dict):
                    parts = list(parts.values())
                for part in parts:
                    if isinstance(part, dict) and "size" in part:
                        tot += int(part["size"])
        return tot
    except Exception:
        return None


def kafka_logdir_bytes():
    """Descobre o log dir do Kafka e retorna seu tamanho em bytes."""
    r = docker("inspect", "-f",
               "{{range .Config.Env}}{{println .}}{{end}}", "kafka")
    logdir = None
    for line in (r.stdout or "").splitlines():
        if line.startswith("KAFKA_LOG_DIRS"):
            logdir = line.split("=", 1)[1].strip('"').split(",")[0]
    cands = [logdir, "/var/lib/kafka/data", "/tmp/kraft-combined-logs",
             "/opt/kafka/data"]
    for c in filter(None, cands):
        r = docker("exec", "kafka", "du", "-sB1", c, timeout=30)
        m = re.match(r"(\d+)", r.stdout or "")
        if m and int(m.group(1)) > 1024:
            return int(m.group(1)), c
    return None, (logdir or "não encontrado")


# ─── cobertura de séries (combos + deltas na janela) ───────────────────────

def series_inventory(t0, t1):
    return ch_query(
        "SELECT Attributes['device_id'] AS d, Attributes['port'] AS p, "
        "Attributes['direction'] AS dir, count() AS c, "
        "max(Value) - min(Value) AS delta "
        "FROM otel_metrics_sum WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({int(t0)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t1)}, 9) "
        "GROUP BY d, p, dir ORDER BY delta DESC")


# ─── fração de valores NOVOS vs repetidos em sdn.port.bytes ────────────────

def new_vs_repeated(t0, t1):
    rows = ch_query(
        "SELECT Attributes['device_id'] AS d, Attributes['port'] AS p, "
        "Attributes['direction'] AS dir, toUnixTimestamp(TimeUnix) AS t, "
        "max(Value) AS v FROM otel_metrics_sum "
        "WHERE MetricName = 'sdn.port.bytes' "
        f"AND TimeUnix >= toDateTime64({int(t0)}, 9) "
        f"AND TimeUnix < toDateTime64({int(t1)}, 9) "
        "GROUP BY d, p, dir, t ORDER BY d, p, dir, t")
    per = {}
    for r in rows:
        per.setdefault((r["d"], r["p"], r["dir"]), []).append(
            (int(r["t"]), float(r["v"])))
    total_pairs = new_pairs = 0
    per_series = {}
    for key, pts in per.items():
        n = novo = 0
        for (t1_, v1), (t2_, v2) in zip(pts, pts[1:]):
            n += 1
            if v2 > v1:
                novo += 1
        total_pairs += n
        new_pairs += novo
        w = t1 - t0
        per_series["|".join(key)] = {
            "rows": len(pts),
            "rows_per_hour": round(len(pts) / w * 3600),
            "novos": novo, "pares": n}
    return {"fracao_novos": (new_pairs / total_pairs) if total_pairs else None,
            "pares": total_pairs, "novos": new_pairs,
            "por_serie": per_series}


# ─── restart do coletor com env override ───────────────────────────────────

def restart_collector(interval_s):
    """Recria o container do coletor com GNMI_SAMPLE_INTERVAL_NS=<intervalo>.

    Config replicado do compose (image rein_collector, network host, volume
    do socket do docker). Zero mudança de código.
    """
    last_err = None
    for tentativa in range(2):
        docker("rm", "-f", "collector")
        r = docker("run", "-d", "--name", "collector", "--network", "host",
                   "-v", "/var/run/docker.sock:/var/run/docker.sock",
                   "-e", f"GNMI_SAMPLE_INTERVAL_NS={int(interval_s * 1e9)}",
                   "rein_collector")
        if r.returncode != 0:
            last_err = f"docker run falhou: {r.stderr[:200]}"
            time.sleep(5)
            continue
        time.sleep(3)
        st = docker("inspect", "-f", "{{.State.Running}}", "collector")
        if st.stdout.strip() == "true":
            return
        logs = docker("logs", "collector", "--tail", "5")
        last_err = f"não subiu: {logs.stdout or logs.stderr}"
        time.sleep(5)
    raise RuntimeError(f"restart do coletor falhou 2x: {last_err}")


def wait_collector_cycles(n=2, timeout=90):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = docker("logs", "collector", "--since", f"{int(time.time() - t0)}s",
                   timeout=30)
        if (r.stdout or "").count("--- cycle") >= n:
            return True
        time.sleep(3)
    return False


def restore_collector():
    """Restaura o coletor com o config do compose (sem override)."""
    compose = os.path.join(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))), "docker-compose.yml")
    docker("compose", "-f", compose, "up", "-d", "--force-recreate",
           "collector", timeout=180)


# ─── fase experimental ──────────────────────────────────────────────────────

def verify_topology():
    devices = onos_get("/devices")["devices"]
    links = onos_get("/links")["links"]
    active = [l for l in links if l.get("state") == "ACTIVE"]
    assert len(devices) == 4, f"esperado 4 devices, obtido {len(devices)}"
    return {"n_devices": len(devices), "n_links_active": len(active)}


def run_phase(res_dir):
    out = {"t_phase0": ts(), "condicoes": []}
    stats = None
    iperf = None
    try:
        r = sh(sys.executable, "_manual_flows.py", "--install")
        print(f"[E2] fluxos: rc={r.returncode}", flush=True)
        topo = verify_topology()
        out["topology"] = topo
        print(f"[E2] topologia: {topo}", flush=True)

        # pilot: 20 s de tráfego + cobertura de série com delta
        docker("exec", "ds0", "iperf3", "-s", "-D")
        time.sleep(1)
        p0 = ts()
        docker("exec", "cl0", "iperf3", "-u", "-b", f"{RATE_M}M", "-l", "1400",
               "-t", str(PILOT_S), "-i", "1", "-J", "-c", "192.168.0.1",
               timeout=PILOT_S + 60)
        p1 = ts()
        inv = series_inventory(p0, p1)
        json.dump(inv, open(os.path.join(res_dir, "pilot_inventory.json"),
                            "w"), indent=2, default=str)
        best = max((float(x["delta"]) for x in inv), default=0)
        out["pilot"] = {"t": [p0, p1], "n_series": len(inv),
                        "best_delta_MB": round(best / 1e6, 2)}
        print(f"[E2] pilot: {out['pilot']}", flush=True)
        if best < 5e6:
            out["aborted"] = ("cobertura de porta com tráfego ausente "
                              f"(melhor delta {best/1e6:.2f} MB)")
            return out

        # tráfego contínuo pelo resto da fase
        total_t = sum(WARMUP_S + WINDOW_S + 30 for _ in CONDITIONS_S) + 60
        iperf = subprocess.Popen(
            ["docker", "exec", "cl0", "iperf3", "-u", "-b", f"{RATE_M}M",
             "-l", "1400", "-t", str(total_t), "-i", "1",
             "-c", "192.168.0.1"],
            stdout=open(os.path.join(res_dir, "iperf_cont.log"), "w"),
            stderr=subprocess.DEVNULL)

        # stream de docker stats pela fase inteira
        stats = StatsSampler(os.path.join(res_dir, "docker_stats.csv"))
        stats.start()
        kbytes0 = kafka_topic_bytes()
        out["kafka_metric"] = "kafka-log-dirs (bytes dos tópicos)"

        for cond in CONDITIONS_S:
            print(f"[E2] condição: intervalo {cond} s", flush=True)
            restart_collector(cond)
            ok = wait_collector_cycles()
            out.setdefault("collector_cycles_ok", []).append(ok)
            time.sleep(WARMUP_S)
            # snapshots NÃO-FATAIS: falha de métrica registra erro na
            # condição e o run continua (nunca mais derruba a fase)
            try:
                snap0 = {"t": ts(), "parts": ch_parts(), "rows": ch_rows(),
                         "offsets": kafka_offsets()}
                if kbytes0 is None:
                    kbytes0 = kafka_topic_bytes()
                snap0["kafka_disk"] = kbytes0
            except Exception as e:
                out["condicoes"].append(
                    {"intervalo_s": cond,
                     "erro_snap0": f"{type(e).__name__}: {e}"})
                print(f"[E2] erro no snap0 ({cond}s): {e}", flush=True)
                continue
            time.sleep(WINDOW_S)
            try:
                kbytes1 = kafka_topic_bytes()
                snap1 = {"t": ts(), "parts": ch_parts(), "rows": ch_rows(),
                         "offsets": kafka_offsets(), "kafka_disk": kbytes1}
                kbytes0 = kbytes1
            except Exception as e:
                out["condicoes"].append(
                    {"intervalo_s": cond, "snap0": snap0,
                     "erro_snap1": f"{type(e).__name__}: {e}"})
                print(f"[E2] erro no snap1 ({cond}s): {e}", flush=True)
                continue
            inv_w = series_inventory(snap0["t"], snap1["t"])
            nvr = new_vs_repeated(snap0["t"], snap1["t"])
            cond_out = {"intervalo_s": cond, "snap0": snap0, "snap1": snap1,
                        "cobertura_fim": inv_w, "novos_vs_repetidos": nvr}
            out["condicoes"].append(cond_out)
            cov_ok = max((float(x["delta"]) for x in inv_w), default=0) > 5e6
            cond_out["cobertura_ok"] = cov_ok
            print(f"[E2] janela {cond}s: rows gauge "
                  f"{snap1['rows']['otel_metrics_gauge'] - snap0['rows']['otel_metrics_gauge']}, "
                  f"cobertura_ok={cov_ok}", flush=True)
        return out
    finally:
        if stats:
            try:
                stats.stop()
            except Exception as e:
                print(f"[E2] erro ao parar stats: {e}", flush=True)
        if iperf:
            try:
                iperf.terminate()
            except Exception:
                pass
        docker("exec", "cl0", "pkill", "-INT", "iperf3")
        docker("exec", "ds0", "pkill", "iperf3")
        try:
            restore_collector()
            print("[E2] coletor restaurado (compose)", flush=True)
        except Exception as e:
            print(f"[E2] FALHA ao restaurar coletor: {e}", flush=True)
        print("[E2] finally concluído", flush=True)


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


# ─── análise ────────────────────────────────────────────────────────────────

def cpu_bucket_stats(rows, t0, t1, name):
    """(media_das_buckets %, mediana_bruta %, IIQ) de um container na janela."""
    import statistics
    sel = [(t, cpu) for t, n, cpu, mem in rows
           if n == name and t0 <= t <= t1 and cpu is not None]
    if not sel:
        return None
    buckets = {}
    for t, cpu in sel:
        b = int((t - t0) // 5)
        buckets.setdefault(b, []).append(cpu)
    bmeans = [statistics.mean(v) for v in buckets.values()]
    raw = [c for _, c in sel]
    q = statistics.quantiles(raw, n=4)
    return {"cpu_bucket_mean": round(statistics.mean(bmeans), 2),
            "cpu_raw_median": round(statistics.median(raw), 2),
            "cpu_raw_iqr": [round(q[0], 2), round(q[2], 2)],
            "n_amostras": len(raw)}


def mem_stats(rows, t0, t1, name):
    sel = [(t, mem) for t, n, cpu, mem in rows
           if n == name and t0 <= t <= t1 and mem is not None]
    if not sel:
        return None
    return {"mem_inicio_MiB": round(sel[0][1], 1),
            "mem_fim_MiB": round(sel[-1][1], 1),
            "mem_media_MiB": round(sum(m for _, m in sel) / len(sel), 1)}


def summarize(res_dir, res):
    rows = load_stats(os.path.join(res_dir, "docker_stats.csv"))
    per_cond = []
    incompletas = [c.get("erro_snap0") or c.get("erro_snap1")
                   for c in res["condicoes"]
                   if "snap0" not in c or "snap1" not in c]
    if incompletas:
        res["condicoes_incompletas"] = incompletas
    for c in res["condicoes"]:
        if "snap0" not in c or "snap1" not in c:
            continue
        t0, t1 = c["snap0"]["t"], c["snap1"]["t"]
        w = t1 - t0
        entry = {"intervalo_s": c["intervalo_s"], "janela_s": round(w, 1)}
        for name in CONTAINERS:
            entry[name] = {"cpu": cpu_bucket_stats(rows, t0, t1, name),
                           "mem": mem_stats(rows, t0, t1, name)}
        parts_d = c["snap1"]["parts"]["bytes_on_disk"] - \
            c["snap0"]["parts"]["bytes_on_disk"]
        parts_u = c["snap1"]["parts"]["data_uncompressed"] - \
            c["snap0"]["parts"]["data_uncompressed"]
        entry["ch_parts"] = {
            "parts_bytes_on_disk_delta_MB": round(parts_d / 1e6, 2),
            "parts_uncompressed_delta_MB": round(parts_u / 1e6, 2)}
        msgs = {}
        for topic in set(c["snap0"]["offsets"]) | set(c["snap1"]["offsets"]):
            msgs[topic] = c["snap1"]["offsets"].get(topic, 0) - \
                c["snap0"]["offsets"].get(topic, 0)
        kdisk = (c["snap1"]["kafka_disk"] - c["snap0"]["kafka_disk"]) \
            if c["snap1"]["kafka_disk"] and c["snap0"]["kafka_disk"] else None
        total_msgs = sum(msgs.values())
        mean_size = (kdisk / total_msgs) if kdisk and total_msgs else None
        entry["kafka_msgs"] = {"mensagens_por_topico": msgs,
                          "mensagens_total": total_msgs,
                          "disco_bytes_delta_MB": round(kdisk / 1e6, 2)
                          if kdisk else None,
                          "tamanho_medio_msg_B": round(mean_size, 1)
                          if mean_size else None,
                          "bytes_por_hora_MB": round(kdisk / w * 3600 / 1e6, 1)
                          if kdisk else None}
        rows_tbl = {}
        for tbl in ("otel_metrics_gauge", "otel_metrics_sum"):
            d = c["snap1"]["rows"][tbl] - c["snap0"]["rows"][tbl]
            rows_tbl[tbl] = {"rows": d, "rows_por_s": round(d / w, 2),
                             "rows_por_hora": round(d / w * 3600)}
        entry["ingestao"] = rows_tbl
        entry["novos_vs_repetidos"] = {
            "fracao_novos": c["novos_vs_repetidos"]["fracao_novos"],
            "por_serie": c["novos_vs_repetidos"]["por_serie"]}
        entry["cobertura_ok"] = c["cobertura_ok"]
        per_cond.append(entry)
    res["por_condicao"] = per_cond

    # ruído entre janelas: as duas condições de 5 s
    fives = [e for e in per_cond if e["intervalo_s"] == 5]
    if len(fives) == 2:
        noise = {}
        for name in CONTAINERS:
            a = fives[0][name]["cpu"]
            b = fives[1][name]["cpu"]
            if a and b:
                noise[name] = {"cpu_bucket_mean": [a["cpu_bucket_mean"],
                                                   b["cpu_bucket_mean"]],
                               "diff_pp": round(abs(
                                   a["cpu_bucket_mean"] -
                                   b["cpu_bucket_mean"]), 2)}
        ra = fives[0]["ingestao"]["otel_metrics_sum"]["rows_por_s"]
        rb = fives[1]["ingestao"]["otel_metrics_sum"]["rows_por_s"]
        noise["rows_por_s_sum"] = [ra, rb]
        res["ruido_entre_janelas_5s"] = noise


def run_test():
    os.makedirs(RESULTS_DIR, exist_ok=True)
    print("=== E2: custo da cadeia de coleta (Kafka direct) ===", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[E2] tentativa {attempt}/{MAX_ATTEMPTS}", flush=True)
        with scenario.rebuild(lft_mode="1", soak_s=60) as s:
            print(f"[E2] scenario pronto: {s.num_devices} devices",
                  flush=True)
            try:
                res = run_phase(RESULTS_DIR)
            except Exception as e:
                import traceback
                res = {"aborted": f"{type(e).__name__}: {e}",
                       "traceback": traceback.format_exc()[-2000:]}
                print(f"[E2] ERRO: {res['aborted']}", flush=True)
            res["meta"] = git_info()
            res["meta"]["attempt"] = attempt
            res["meta"]["retries_declarados"] = attempt - 1
            if res.get("aborted") and attempt < MAX_ATTEMPTS:
                json.dump(res, open(os.path.join(RESULTS_DIR,
                                                 "summary.json"), "w"),
                          indent=2, default=str)
                print(f"[E2] abortou ({res['aborted']}) — re-subindo",
                      flush=True)
                continue
            if not res.get("aborted"):
                try:
                    summarize(RESULTS_DIR, res)
                except Exception as e:
                    import traceback
                    res["summarize_error"] = f"{type(e).__name__}: {e}"
                    res["summarize_traceback"] = traceback.format_exc()[-2000:]
                    print(f"[E2] erro no summarize: {e}", flush=True)
            json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"),
                                "w"), indent=2, default=str)
            print(f"[E2] summary -> {RESULTS_DIR}/summary.json", flush=True)
            break


# ─── plot ───────────────────────────────────────────────────────────────────

def _fig_text_check(fig, name, max_print=15):
    """Verificação FORTE: sobreposição par-a-par (> 4 px²) e artistas de
    texto fora da área da figura. FALHA se houver qualquer problema."""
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
    legenda ABAIXO (fig.legend, eixos gêmeos incluídos), rótulo de canto,
    checagens fortes de texto e artistas."""
    fig, ax = plt.subplots(figsize=(6.3, 3.6), layout="constrained")
    draw(ax)
    ax.set_title("")
    for a in fig.axes:
        a.tick_params(labelsize=9)
        for lbl in (a.xaxis.label, a.yaxis.label):
            if lbl.get_text():
                lbl.set_fontsize(9)
        for tx in a.texts:
            tx.set_fontsize(max(9, tx.get_fontsize()))
    handles, labels_ = [], []
    for a in fig.axes:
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
    _markers_inside(fig, f"{os.path.basename(base)}_{letter}")
    _fig_text_check(fig, f"{os.path.basename(base)}_{letter}")
    plt.close(fig)


def _markers_inside(fig, name, max_print=10):
    """Falha se algum MARCADOR de dados estiver fora dos limites do seu
    axes (cortado na borda)."""
    bad = 0
    for ax in fig.axes:
        x0d, x1d = ax.get_xlim()
        y0d, y1d = ax.get_ylim()
        for ln in ax.lines:
            if ln.get_marker() == "None":
                continue
            for px, py in zip(ln.get_xdata(), ln.get_ydata()):
                if not (x0d <= px <= x1d and y0d <= py <= y1d):
                    print(f"MARCADOR FORA em {name}: ({px:g},{py:g}) "
                          f"fora de x[{x0d:g},{x1d:g}] y[{y0d:g},{y1d:g}]")
                    bad += 1
                    if bad >= max_print:
                        raise RuntimeError(f"{name}: marcador cortado")
    if bad:
        raise RuntimeError(f"{name}: {bad} marcadores fora dos eixos")


def _save_ingest_panel(plt, draw_top, draw_bottom, base):
    """E2_b: DOIS eixos empilhados (sharex) numa figura 6,3x3,6 — sem
    eixo gêmeo; topo = rows/s (círculos azuis), base = MB/h (quadrados
    laranja); y de 0 a 1,2x máx em ambos; ticks x só na base; rótulo de
    canto fora dos dados; checagens de texto e de marcadores."""
    fig, (axt, axb) = plt.subplots(2, 1, figsize=(6.3, 3.6), sharex=True,
                                   layout="constrained")
    draw_top(axt)
    draw_bottom(axb)
    for a in fig.axes:
        a.tick_params(labelsize=9)
        for lbl in (a.xaxis.label, a.yaxis.label):
            if lbl.get_text():
                lbl.set_fontsize(9)
        for tx in a.texts:
            tx.set_fontsize(max(9, tx.get_fontsize()))
    handles, labels_ = [], []
    for a in fig.axes:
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
        fig.legend(hh, ll, loc="outside lower center", ncols=2,
                   fontsize=9, frameon=False)
    # rótulo de canto FORA da região de dados (acima do eixo superior)
    axt.text(0.0, 1.04, "(b)", transform=axt.transAxes,
             fontsize=9, va="bottom", ha="left")
    for ext in ("png", "pdf"):
        path = f"{base}_b.{ext}"
        fig.savefig(path, dpi=300)
        print(f"Panel saved: {path}")
    for a in fig.axes:
        n = len(a.lines) + len(a.containers) + len(a.patches) \
            + len(a.collections)
        print(f"  [artistas] {os.path.basename(base)}_b: {n} plotados")
        if n == 0:
            raise RuntimeError(f"{base}_b: axes sem artistas")
    _markers_inside(fig, f"{os.path.basename(base)}_b")
    _fig_text_check(fig, f"{os.path.basename(base)}_b")
    plt.close(fig)


def plot_charts():
    from _utils import setup_matplotlib
    plt = setup_matplotlib()
    with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
        s = json.load(f)
    if s.get("aborted") or "por_condicao" not in s:
        print("run abortado — sem plot")
        return
    conds = s["por_condicao"]
    # eixo x ordenado por intervalo (1, 5, 5, 10) com a ordem do run
    # (1ª..4ª) visível — separa deriva temporal de efeito de intervalo
    order = sorted(range(len(conds)),
                   key=lambda i: (conds[i]["intervalo_s"], i))
    conds = [conds[i] for i in order]
    ordinais = ["1ª", "2ª", "3ª", "4ª"]
    labels = [f"{e['intervalo_s']} s ({ordinais[order[i]]} janela)"
              for i, e in enumerate(conds)]
    colors = {"collector": "#1565C0", "otel-collector": "#2E7D32",
              "kafka": "#E65100", "clickhouse": "#6A1B9A", "c1": "#C62828"}
    base = os.path.join(os.path.dirname(os.path.dirname(RESULTS_DIR)),
                        "E2_cost_collection")

    def _ticks(ax):
        ax.set_xticks(range(len(conds)))
        ax.set_xticklabels(labels, fontsize=9)
        ax.tick_params(axis="y", labelsize=9)
        ax.set_xlabel("intervalo de amostra (s)")

    # (1) CPU por container por condição — otel-collector marcado ≈ 0
    def draw_cpu(ax):
        width = 0.15
        for i, name in enumerate(CONTAINERS):
            vals = [e[name]["cpu"]["cpu_bucket_mean"]
                    if e[name]["cpu"] else 0 for e in conds]
            lbl = "otel-collector (≈ 0)" if name == "otel-collector" \
                else name
            ax.bar([j + (i - 2) * width for j in range(len(conds))], vals,
                   width=width, color=colors[name], label=lbl)
        _ticks(ax)
        ax.set_ylabel("CPU média (%)")  # detalhe da janela de 5 s: legenda da tese

    # (2) ingestão: rows/s (esq.) e MB/h (dir.) — marcadores distintos e
    #     cores dos rótulos de eixo casando com as séries
    rows_s = [e["ingestao"]["otel_metrics_sum"]["rows_por_s"] +
              e["ingestao"]["otel_metrics_gauge"]["rows_por_s"]
              for e in conds]
    bh = [e["kafka_msgs"]["bytes_por_hora_MB"] or 0 for e in conds]

    def draw_ingest_top(ax):
        """Painel E2_b (superior): rows/s — círculos azuis, y de 0 a
        1,2x máx (marcadores nunca cortados)."""
        ax.plot(range(len(conds)), rows_s, marker="o", linestyle="None",
                color="#1565C0", label="rows/s ingeridos")
        ax.set_ylim(0, max(rows_s) * 1.2)
        ax.set_ylabel("rows/s", color="#1565C0")
        ax.tick_params(axis="y", labelcolor="#1565C0")
        ax.set_xticks(range(len(conds)))
        ax.tick_params(labelbottom=False)  # ticks x só no eixo inferior

    def draw_ingest_bottom(ax):
        """Painel E2_b (inferior): MB/h — quadrados laranja, y de 0 a
        1,2x máx; carrega os rótulos x compartilhados."""
        ax.plot(range(len(conds)), bh, marker="s", linestyle="None",
                color="#E65100", label="bytes/h no Kafka (em disco)")
        ax.set_ylim(0, max(bh) * 1.2)
        ax.set_ylabel("MB/h", color="#E65100")
        ax.tick_params(axis="y", labelcolor="#E65100")
        _ticks(ax)

    def draw_ingest(ax):
        """Combinada (mantida com eixo gêmeo; o painel individual b usa a
        versão empilhada sem twin)."""
        ax.plot(range(len(conds)), rows_s, marker="o", linestyle="None",
                color="#1565C0", label="rows/s ingeridos")
        ax.set_ylim(0, max(rows_s) * 1.2)
        ax.set_ylabel("rows/s", color="#1565C0")
        ax.tick_params(axis="y", labelcolor="#1565C0")
        _ticks(ax)
        ax2 = ax.twinx()
        ax2.plot(range(len(conds)), bh, marker="s", linestyle="None",
                 color="#E65100", label="bytes/h no Kafka (em disco)")
        ax2.set_ylim(0, max(bh) * 1.2)
        ax2.set_ylabel("MB/h", color="#E65100")
        ax2.tick_params(axis="y", labelcolor="#E65100", labelsize=9)
        ax2.tick_params(labelbottom=False)
        ax2.xaxis.label.set_fontsize(9)

    # (3) fração de exports com valor NOVO
    def draw_novos(ax):
        fr = [e["novos_vs_repetidos"]["fracao_novos"] or 0 for e in conds]
        ax.bar(range(len(conds)), [f * 100 for f in fr], color="#2E7D32")
        _ticks(ax)
        ax.set_ylabel("exports com valor novo (%)")

    # (4) memória média por container — marcadores (condições não são
    #     série contínua)
    def draw_mem(ax):
        for name in CONTAINERS:
            vals = [e[name]["mem"]["mem_media_MiB"]
                    if e[name]["mem"] else 0 for e in conds]
            ax.plot(range(len(conds)), vals, marker="o", linestyle="None",
                    color=colors[name], label=name)
        _ticks(ax)
        ax.set_ylabel("memória média na janela (MiB)")

    # combinada (mantida) + painéis individuais E2_a..d
    fig, axes = plt.subplots(2, 2, figsize=(13, 8))
    draw_cpu(axes[0][0])
    draw_ingest(axes[0][1])
    draw_novos(axes[1][0])
    draw_mem(axes[1][1])
    axes[0][0].set_title("CPU por container (tráfego constante de "
                         "20 Mbit/s)", fontsize=9)
    axes[0][1].set_title("Ingestão e volume por condição", fontsize=9)
    axes[1][0].set_title("Novos vs repetidos", fontsize=9)
    axes[1][1].set_title("Memória média por container", fontsize=9)
    for row in axes:
        for ax in row:
            leg = ax.get_legend()
            if leg:
                leg.set_fontsize(7)
    fig.tight_layout()
    for ext in ("png", "pdf"):
        path = f"{base}.{ext}"
        fig.savefig(path, dpi=300, bbox_inches="tight")
        print(f"Chart saved: {path}")
    plt.close(fig)
    _save_panel(plt, draw_cpu, base, "a")
    _save_ingest_panel(plt, draw_ingest_top, draw_ingest_bottom, base)
    _save_panel(plt, draw_novos, base, "c")
    _save_panel(plt, draw_mem, base, "d")


if __name__ == "__main__":
    if "--run" in sys.argv:
        run_test()
    elif "--reanalyze" in sys.argv:
        with open(os.path.join(RESULTS_DIR, "summary.json")) as f:
            res = json.load(f)
        if res.get("summarize_error"):
            res.pop("summarize_error", None)
            res.pop("summarize_traceback", None)
        summarize(RESULTS_DIR, res)
        json.dump(res, open(os.path.join(RESULTS_DIR, "summary.json"), "w"),
                  indent=2, default=str)
        print(f"[E2] reanalisado -> {RESULTS_DIR}/summary.json")
    elif "--plot" in sys.argv:
        plot_charts()
    else:
        print("Usage: python3 E2_cost_collection.py --run | --plot")
