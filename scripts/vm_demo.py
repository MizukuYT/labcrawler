"""Подключение настоящих серверов в локальной сети (например, клонов Linux-ВМ в VirtualBox) к стенду Docker Compose.

    docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml up -d --build
    python scripts/vm_demo.py --server labcrawler-w2=192.168.0.32:4 --server labcrawler-w3=192.168.0.55:8 \
                              --server labcrawler-w4=192.168.0.87:16                # SSH-проверка + установка агентов
    ... --run                 # + задание на этих серверах до завершения
    ... --fail-demo           # + отказ одного сервера (SIGKILL агента), передача блока, возврат, проверка целостности
    ... --with-containers     # добавить к заданию три контейнерных сервера стенда (agent-1..3)

Требования к серверам и сети — docs/linux-vm-setup.md. Ключи хостов серверов должны быть в secrets/known_hosts (строгая проверка).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml"), "-f", str(ROOT / "deploy" / "compose.vm.yml")]
MOCK = "http://localhost:9000"


@dataclass
class Srv:
    name: str
    host: str
    threads: int
    wid: str = ""


def sh(*a: str, timeout: int = 300) -> str:
    r = subprocess.run(a, capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(ROOT))
    if r.returncode:
        raise RuntimeError(f"{' '.join(a[:6])}…: {r.stderr.strip()[-300:]}")
    return r.stdout


def psql(sql: str) -> str:
    return sh(*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "lc", "-d", "lc", "-At", "-c", sql).strip()


def vm(s: Srv, cmd: str, user: str = "downloader") -> str:
    """Команда на сервере по SSH (тот же ключ и строгий known_hosts, что у координатора)."""
    # относительные пути (sh() выполняется в корне проекта): в параметрах ssh пробелы в пути ломают разбор
    return sh("ssh", "-i", "secrets/worker-key", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
              "-o", "UserKnownHostsFile=secrets/known_hosts", "-o", "ConnectTimeout=10", f"{user}@{s.host}", cmd, timeout=60)


def wait(fn, timeout: float, step: float = 1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    raise TimeoutError("не дождались")


def clean_storage(s: Srv) -> None:
    """Каталог хранения сервера — только файлы прошлых показов: очищаем, чтобы проверка целостности считала файлы этого задания."""
    vm(s, "find /data/videos -mindepth 1 -delete")
    print(f"     {s.name}: каталог хранения /data/videos очищен (файлов: {vm(s, 'find /data/videos -type f | wc -l').strip()})", flush=True)


def parse_server(text: str) -> Srv:
    name, rest = text.split("=", 1)
    host, _, thr = rest.partition(":")
    return Srv(name, host, int(thr or 8))


def admin_client() -> httpx.Client:
    """Вход администратором: пароль из secrets/demo-users.txt (его ведёт владелец стенда), иначе из тома стенда."""
    ca = Path(tempfile.mkdtemp()) / "root.crt"
    ca.write_text(sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt").strip() + "\n", encoding="utf-8")
    local = ROOT / "secrets" / "demo-users.txt"
    text = local.read_text(encoding="utf-8") if local.exists() and local.stat().st_size else \
        sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap", "/demo/demo-users.txt")
    pw = dict(line.split(": ") for line in text.strip().splitlines())["administrator"]
    c = httpx.Client(base_url="https://localhost:8443", verify=str(ca), timeout=120)
    r = c.post("/api/auth/login", json={"username": "administrator", "password": pw})
    r.raise_for_status()
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    return c


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", action="append", required=True, metavar="ИМЯ=АДРЕС[:ПОТОКИ]", help="рабочий сервер (можно несколько раз)")
    ap.add_argument("--with-containers", action="store_true", help="добавить контейнерные серверы стенда agent-1..3")
    ap.add_argument("--ids", type=int, default=3000)
    ap.add_argument("--job", type=int, help="использовать уже созданное задание (по умолчанию создаётся новое)")
    ap.add_argument("--run", action="store_true", help="после установки агентов запустить задание до завершения")
    ap.add_argument("--fail-demo", action="store_true",
                    help="сценарий отказа: жёстко убить агента на сервере --victim во время задания, дождаться передачи блока, вернуть агента")
    ap.add_argument("--victim", help="имя сервера для сценария отказа (по умолчанию первый из --server)")
    ap.add_argument("--live-server", metavar="ИМЯ=АДРЕС[:ПОТОКИ]",
                    help="сервер, который добавляется К УЖЕ РАБОТАЮЩЕМУ заданию без его остановки (раздел 6.1, 18)")
    a = ap.parse_args()
    servers = [parse_server(t) for t in a.server]
    live = parse_server(a.live_server) if a.live_server else None
    victim = next((s for s in servers if s.name == a.victim), servers[0]) if a.victim else servers[0]

    c = admin_client()

    httpx.post(f"{MOCK}/_admin/reset", timeout=15)
    httpx.post(f"{MOCK}/_admin/config", json={"latency_ms": 20, "file_size": 3 * 1024 * 1024, "slow_bps": 6 * 1024 * 1024}, timeout=15)
    lines = ""
    if a.with_containers:
        lines += "".join(
            f"  - {{name: agent-{i}, host: agent-{i}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
            f"threads: {t}, min_free_space_gb: 1, storage_path: /data/videos}}\n" for i, t in ((1, 4), (2, 8), (3, 16)))
    lines += "".join(
        f"  - {{name: {s.name}, host: {s.host}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
        f"threads: {s.threads}, min_free_space_gb: 2, storage_path: /data/videos}}\n" for s in servers)
    yaml = (f"job:\n  range: {{from: 0, to: {a.ids}}}\n  chunk_size: 150\n  lease_seconds: 20\n  global_rate_limit_rps: 60\n"
            "  url_template: \"http://mock:9000/{id}\"\n  allowed_hosts: [mock]\n  request_timeout_seconds: 20\n"
            f"servers:\n{lines}")
    if a.job:
        job = a.job
        print(f"[1] использую задание #{job}")
    else:
        r = c.post("/api/jobs", json={"name": "vm-" + "+".join(s.name for s in servers), "config_yaml": yaml})
        r.raise_for_status()
        job = r.json()["id"]
        print(f"[1] задание #{job} создано: " + ", ".join(f"{s.name} ({s.host}, {s.threads} потоков)" for s in servers)
              + (" + контейнеры agent-1..3" if a.with_containers else ""))

    byname = {w["name"]: w["id"] for w in c.get("/api/workers").json()}
    for s in servers:
        s.wid = byname[s.name]
        chk = c.post(f"/api/workers/{s.wid}/check").json()
        print(f"[2] {s.name}: проверка SSH ok={chk.get('ok')} ({chk.get('latency_ms', 0):.0f} мс) {chk.get('error') or ''}")
        if not chk.get("ok"):
            return 1
        clean_storage(s)
    for s in servers:
        dep = c.post(f"/api/workers/{s.wid}/deploy", params={"wait_s": 240}, timeout=900).json()
        print(f"[3] {s.name}: установка агента ok={dep.get('ok')} registered={dep.get('registered')} режим={dep.get('mode')} "
              f"сборка={dep.get('build_id')} шагов={len(dep.get('steps', []))}")
        if not (dep.get("ok") and dep.get("registered")):
            print("     ", dep)
            return 1
    if a.fail_demo:
        return fail_demo(c, job, servers, victim, a, live)
    if not a.run:
        return 0

    c.post(f"/api/jobs/{job}/start").raise_for_status()
    print(f"[4] задание #{job} запущено; жду завершения…")
    wait(lambda: c.get(f"/api/jobs/{job}").json()["state"] in ("completed", "failed", "stopped"), 1500, 5)
    j = c.get(f"/api/jobs/{job}").json()
    print(f"[5] состояние {j['state']}; статистика: {j['stats']}")
    per = psql(f"select w.name, count(*) from range_chunks c join workers w on w.id=c.leased_by where c.job_id={job} and c.status='done' group by 1 order by 1")
    print("     блоков выполнено по серверам:\n     " + per.replace("\n", "\n     "))
    return 0 if j["state"] == "completed" else 1


def add_live_server(c: httpx.Client, job: int, s: Srv, check) -> None:
    """Добавление сервера к работающему заданию: регистрация в задании, SSH-проверка, установка агента, первый блок."""
    r = c.post(f"/api/jobs/{job}/servers", json={"name": s.name, "host": s.host, "ssh_port": 22, "ssh_user": "downloader",
                                                  "ssh_key": "/run/secrets/worker-key", "threads": s.threads,
                                                  "storage_path": "/data/videos", "min_free_space_gb": 2})
    r.raise_for_status()
    s.wid = r.json()["worker_id"]
    clean_storage(s)
    print(f"[5] к работающему заданию добавлен сервер {s.name} ({s.host}, {s.threads} потоков); задание не останавливалось")
    chk = c.post(f"/api/workers/{s.wid}/check").json()
    dep = c.post(f"/api/workers/{s.wid}/deploy", params={"wait_s": 240}, timeout=900).json()
    check(bool(chk.get("ok") and dep.get("ok") and dep.get("registered")),
          f"{s.name}: SSH-проверка и установка агента ({dep.get('mode')}), агент зарегистрирован")
    wait(lambda: psql(f"select 1 from range_chunks where job_id={job} and leased_by='{s.wid}'"), 180, 1)
    check(c.get(f"/api/jobs/{job}").json()["state"] == "running", f"{s.name} получил блоки, задание всё время работало")


def fail_demo(c: httpx.Client, job: int, servers: list[Srv], victim: Srv, a, live: Srv | None = None) -> int:
    """Отказ настоящего сервера: SIGKILL агента (без освобождения блока) + остановка службы, чтобы systemd не перезапустил его
    за 3 с (быстрее срока аренды). Аренда истекает, блок достаётся другому серверу; потом агент возвращается."""
    ok = True

    def check(cond: bool, text: str) -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"     {'PASS' if cond else 'FAIL'}  {text}", flush=True)

    c.post(f"/api/jobs/{job}/start").raise_for_status()
    print(f"[4] задание #{job} запущено на {len(servers)} серверах")
    if live:
        wait(lambda: psql(f"select 1 from range_chunks where job_id={job} and next_id > range_start"), 120, 1)
        add_live_server(c, job, live, check)
        servers = servers + [live]
    print(f"     жду, пока {victim.name} возьмёт блок и начнёт его обрабатывать…")
    held = wait(lambda: psql(f"select c.id, c.range_start, c.next_id from range_chunks c where c.job_id={job} and c.status='leased' "
                             f"and c.leased_by='{victim.wid}' and c.next_id > c.range_start"), 180, 1)
    cid = int(held.split("|")[0])
    print(f"     блок {cid} ({held}) арендован {victim.name}")
    t0 = time.monotonic()
    vm(victim, "systemctl --user kill -s KILL lc-agent; systemctl --user stop lc-agent; sleep 1")
    print(f"[5] агент на {victim.name} убит (SIGKILL), служба остановлена — как отказ сервера")
    check(vm(victim, "pgrep -fc '[l]c_agent' || true").strip() == "0", "на сервере не осталось процессов агента")
    wait(lambda: psql(f"select 1 from events where op='lease.reaped' and chunk_id={cid}") or
         psql(f"select 1 from range_chunks where id={cid} and (leased_by is distinct from '{victim.wid}' or status<>'leased')"), 120, 1)
    dt = time.monotonic() - t0
    print(f"[6] аренда блока {cid} истекла через {dt:.0f} с (срок аренды 20 с + интервал проверки), блок возвращён в очередь")
    by_lease = psql(f"select count(*) from events where chunk_id={cid} and op in ('lease.reaped','lease.expired')")
    check(int(by_lease) > 0, "блок возвращён по истечении аренды (события lease.reaped/lease.expired), а не по сообщению от агента")
    new_owner = wait(lambda: psql(f"select w.name from range_chunks c join workers w on w.id=c.leased_by where c.id={cid} and w.id<>'{victim.wid}'"), 120, 1)
    print(f"     блок {cid} передан серверу {new_owner}")
    check(new_owner != victim.name, "блок продолжает другой сервер")
    st = {w["name"]: w["status"] for w in c.get("/api/workers").json()}[victim.name]
    check(st != "online", f"в интерфейсе {victim.name} больше не online (статус: {st})")

    vm(victim, "systemctl --user start lc-agent")
    print(f"[7] служба на {victim.name} запущена снова")
    wait(lambda: {w["name"]: w["status"] for w in c.get("/api/workers").json()}[victim.name] == "online", 90, 1)
    check(True, f"{victim.name} снова online (токен и журнал сохранены, повторная регистрация не нужна)")
    wait(lambda: c.get(f"/api/jobs/{job}").json()["state"] in ("completed", "failed", "stopped"), 1500, 5)
    j = c.get(f"/api/jobs/{job}").json()
    print(f"[8] задание {j['state']}: {j['stats']}")
    per = psql(f"select w.name, count(*) from range_chunks c join workers w on w.id=c.leased_by where c.job_id={job} and c.status='done' group by 1 order by 1")
    print("     блоков выполнено по серверам: " + per.replace("\n", ", "))
    total = psql(f"select count(*), count(distinct external_id) from items where job_id={job}")
    files = psql(f"select count(*) from files f join downloads d on d.id=f.download_id join items i on i.id=d.item_id where i.job_id={job}")
    dup = psql(f"select count(*) from (select i.id from files f join downloads d on d.id=f.download_id join items i on i.id=d.item_id "
               f"where i.job_id={job} group by i.id having count(*)>1) x")
    done = psql(f"select count(*) from items where job_id={job} and status='completed'")
    disk = {s.name: vm(s, "echo $(find /data/videos -name video.mp4 | wc -l) $(find /data/videos -name '*.part' | wc -l)").split() for s in servers}
    print(f"     элементов/уникальных: {total}; завершено: {done}; файлов в реестре: {files}; элементов с несколькими файлами: {dup}")
    print("     video.mp4 / .part на дисках серверов: " + "; ".join(f"{k}: {v[0]}/{v[1]}" for k, v in disk.items()))
    check(j["state"] == "completed", "задание завершено")
    if live:
        check(int(psql(f"select count(*) from range_chunks where job_id={job} and status='done' and leased_by='{live.wid}'")) > 0,
              f"добавленный на лету {live.name} выполнил блоки")
    check(total.split("|")[0] == total.split("|")[1] == str(a.ids + 1), f"каждый из {a.ids + 1} ID записан ровно один раз")
    check(done == files and dup == "0", "файлов столько же, сколько завершённых материалов; дублей нет")
    check(a.with_containers or sum(int(v[0]) for v in disk.values()) == int(files), "все файлы реестра лежат на дисках серверов, ни одного лишнего")
    # Недокачанные .part могут остаться после отказа: у убитого агента и у сервера, которому передан блок (его повторная загрузка
    # отменена, потому что материал уже скачан другим сервером). Это допустимо, если каждый такой материал завершён в реестре;
    # агент удаляет остатки сам через 15 минут (stale_part_s).
    leftovers = {}
    for s in servers:
        for path in vm(s, "find /data/videos -name '*.part'").split():
            leftovers.setdefault(s.name, []).append(int(path.split("/")[3]))
    unfinished = [i for ids in leftovers.values() for i in ids
                  if psql(f"select status from items where job_id={job} and external_id={i}") != "completed"]
    n_left = sum(len(v) for v in leftovers.values())
    check(not unfinished, f"остатков .part: {n_left} ({', '.join(f'{k}: {len(v)}' for k, v in leftovers.items()) or 'нет'}); "
                          "все они относятся к материалам, уже завершённым в реестре (потерь нет)")
    print("ИТОГ:", "все проверки пройдены" if ok else "ЕСТЬ ПРОВАЛЫ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
