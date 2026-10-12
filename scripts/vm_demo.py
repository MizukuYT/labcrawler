"""Подключение настоящего сервера в локальной сети (например, Linux в VirtualBox) к стенду Docker Compose.

    docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml up -d --build
    python scripts/vm_demo.py --host 192.168.0.91 --name labcrawler-w1            # проверка SSH + установка агента
    python scripts/vm_demo.py --host 192.168.0.91 --name labcrawler-w1 --run      # + задание на четырёх серверах

Требования к серверу и сети — docs/linux-vm-setup.md. Ключ хоста сервера должен быть в secrets/known_hosts (строгая проверка).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml"), "-f", str(ROOT / "deploy" / "compose.vm.yml")]
MOCK = "http://localhost:9000"


def sh(*a: str, timeout: int = 300) -> str:
    r = subprocess.run(a, capture_output=True, text=True, encoding="utf-8", timeout=timeout, cwd=str(ROOT))
    if r.returncode:
        raise RuntimeError(f"{' '.join(a[:6])}…: {r.stderr.strip()[-300:]}")
    return r.stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="адрес сервера в сети, например 192.168.0.91")
    ap.add_argument("--name", default="labcrawler-w1")
    ap.add_argument("--user", default="downloader")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--ids", type=int, default=3000)
    ap.add_argument("--job", type=int, help="использовать уже созданное задание (по умолчанию создаётся новое)")
    ap.add_argument("--run", action="store_true", help="после установки агента запустить задание на четырёх серверах")
    ap.add_argument("--fail-demo", action="store_true",
                    help="сценарий отказа на настоящем сервере: жёстко убить агента во время задания, дождаться передачи блока, вернуть агента")
    a = ap.parse_args()

    ca = Path(tempfile.mkdtemp()) / "root.crt"
    ca.write_text(sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt").strip() + "\n", encoding="utf-8")
    pw = dict(line.split(": ") for line in sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap",
                                              "/demo/demo-users.txt").strip().splitlines())["administrator"]
    c = httpx.Client(base_url="https://localhost:8443", verify=str(ca), timeout=120)
    r = c.post("/api/auth/login", json={"username": "administrator", "password": pw})
    r.raise_for_status()
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]

    httpx.post(f"{MOCK}/_admin/reset", timeout=15)
    httpx.post(f"{MOCK}/_admin/config", json={"latency_ms": 20, "file_size": 3 * 1024 * 1024, "slow_bps": 6 * 1024 * 1024}, timeout=15)
    servers = "".join(
        f"  - {{name: agent-{i}, host: agent-{i}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
        f"threads: {t}, min_free_space_gb: 1, storage_path: /data/videos}}\n" for i, t in ((1, 4), (2, 8), (3, 16)))
    servers += (f"  - {{name: {a.name}, host: {a.host}, ssh_port: 22, ssh_user: {a.user}, ssh_key: /run/secrets/worker-key, "
                f"threads: {a.threads}, min_free_space_gb: 2, storage_path: /data/videos}}\n")
    yaml = (f"job:\n  range: {{from: 0, to: {a.ids}}}\n  chunk_size: 150\n  lease_seconds: 20\n  global_rate_limit_rps: 60\n"
            "  url_template: \"http://mock:9000/{id}\"\n  allowed_hosts: [mock]\n  request_timeout_seconds: 20\n"
            f"servers:\n{servers}")
    if a.job:
        job = a.job
        print(f"[1] использую задание #{job}")
    else:
        r = c.post("/api/jobs", json={"name": f"vm-{a.name}", "config_yaml": yaml})
        r.raise_for_status()
        job = r.json()["id"]
        print(f"[1] задание #{job} создано: серверы agent-1..3 (контейнеры) и {a.name} ({a.host})")

    wid = {w["name"]: w["id"] for w in c.get("/api/workers").json()}[a.name]
    chk = c.post(f"/api/workers/{wid}/check").json()
    print(f"[2] проверка SSH: ok={chk.get('ok')}  {chk}")
    if not chk.get("ok"):
        return 1
    dep = c.post(f"/api/workers/{wid}/deploy", params={"wait_s": 240}, timeout=900).json()
    print(f"[3] установка агента: ok={dep.get('ok')} registered={dep.get('registered')} режим={dep.get('mode')} сборка={dep.get('build_id')}")
    for st in dep.get("steps", []):
        print("     -", str(st)[:160])
    if not (dep.get("ok") and dep.get("registered")):
        return 1
    if a.fail_demo:
        return fail_demo(c, job, wid, a)
    if not a.run:
        return 0

    c.post(f"/api/jobs/{job}/start").raise_for_status()
    print(f"[4] задание #{job} запущено; жду завершения…")
    t0 = time.monotonic()
    while time.monotonic() - t0 < 1500:
        j = c.get(f"/api/jobs/{job}").json()
        if j["state"] in ("completed", "failed", "stopped"):
            break
        time.sleep(5)
    j = c.get(f"/api/jobs/{job}").json()
    per = {w["name"]: w for w in c.get("/api/workers").json()}
    print(f"[5] состояние {j['state']}; статистика: {j['stats']}")
    chunks = sh(*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "lc", "-d", "lc", "-At", "-c",
                f"select w.name, count(*) from range_chunks c join workers w on w.id=c.leased_by where c.job_id={job} and c.status='done' group by 1 order by 1")
    print("     блоков выполнено по серверам:\n     " + chunks.strip().replace("\n", "\n     "))
    print(f"     версия агента на {a.name}: {per[a.name].get('agent_version')}")
    return 0 if j["state"] == "completed" else 1


def psql(sql: str) -> str:
    return sh(*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "lc", "-d", "lc", "-At", "-c", sql).strip()


def vm(a, cmd: str) -> str:
    """Команда на сервере по SSH (тот же ключ и строгий known_hosts, что у координатора)."""
    # относительные пути (sh() выполняется в корне проекта): в параметрах ssh пробелы в пути ломают разбор
    return sh("ssh", "-i", "secrets/worker-key", "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
              "-o", "UserKnownHostsFile=secrets/known_hosts", "-o", "ConnectTimeout=10",
              f"{a.user}@{a.host}", cmd, timeout=60)


def wait(fn, timeout: float, step: float = 1.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    raise TimeoutError("не дождались")


def fail_demo(c: httpx.Client, job: int, wid: str, a) -> int:
    """Отказ настоящего сервера: SIGKILL агента (без освобождения блока) + остановка службы, чтобы systemd не перезапустил его
    за 3 с (быстрее срока аренды). Аренда истекает, блок достаётся другому серверу; потом агент возвращается."""
    ok = True

    def check(cond: bool, text: str) -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"     {'PASS' if cond else 'FAIL'}  {text}", flush=True)

    c.post(f"/api/jobs/{job}/start").raise_for_status()
    print(f"[4] задание #{job} запущено; жду, пока {a.name} возьмёт блок и начнёт его обрабатывать…")
    held = wait(lambda: psql(f"select c.id, c.range_start, c.next_id from range_chunks c where c.job_id={job} and c.status='leased' "
                             f"and c.leased_by='{wid}' and c.next_id > c.range_start"), 180, 1)
    cid = int(held.split("|")[0])
    print(f"     блок {cid} ({held}) арендован {a.name}")
    t0 = time.monotonic()
    vm(a, "systemctl --user kill -s KILL lc-agent; systemctl --user stop lc-agent; sleep 1; "
          "echo процессов агента: $(pgrep -fc '[l]c_agent' || true)")
    print(f"[5] агент на {a.name} убит (SIGKILL), служба остановлена — как отказ сервера")
    check(vm(a, "pgrep -fc '[l]c_agent' || true").strip() == "0", "на сервере не осталось процессов агента")
    wait(lambda: psql(f"select 1 from events where op='lease.reaped' and chunk_id={cid}") or
         psql(f"select 1 from range_chunks where id={cid} and (leased_by is distinct from '{wid}' or status<>'leased')"), 120, 1)
    dt = time.monotonic() - t0
    print(f"[6] аренда блока {cid} истекла через {dt:.0f} с (срок аренды 20 с + интервал проверки), блок возвращён в очередь")
    check(dt >= 10, "блок не возвращён мгновенно: ждали истечения аренды, а не сообщения от агента")
    new_owner = wait(lambda: psql(f"select w.name from range_chunks c join workers w on w.id=c.leased_by where c.id={cid} and w.id<>'{wid}'"), 120, 1)
    print(f"     блок {cid} передан серверу {new_owner}")
    check(new_owner != a.name, "блок продолжает другой сервер")
    st = {w["name"]: w["status"] for w in c.get("/api/workers").json()}[a.name]
    check(st != "online", f"в интерфейсе {a.name} больше не online (статус: {st})")

    vm(a, "systemctl --user start lc-agent")
    print(f"[7] служба на {a.name} запущена снова")
    wait(lambda: {w["name"]: w["status"] for w in c.get("/api/workers").json()}[a.name] == "online", 90, 1)
    check(True, f"{a.name} снова online (токен и журнал сохранены, повторная регистрация не нужна)")
    wait(lambda: c.get(f"/api/jobs/{job}").json()["state"] in ("completed", "failed", "stopped"), 1200, 5)
    j = c.get(f"/api/jobs/{job}").json()
    print(f"[8] задание {j['state']}: {j['stats']}")
    total = psql(f"select count(*), count(distinct external_id) from items where job_id={job}")
    files = psql(f"select count(*) from files f join downloads d on d.id=f.download_id join items i on i.id=d.item_id where i.job_id={job}")
    dup = psql(f"select count(*) from (select i.id from files f join downloads d on d.id=f.download_id join items i on i.id=d.item_id "
               f"where i.job_id={job} group by i.id having count(*)>1) x")
    done = psql(f"select count(*) from items where job_id={job} and status='completed'")
    on_vm = vm(a, "echo $(find /data/videos -name video.mp4 | wc -l) $(find /data/videos -name '*.part' | wc -l)").split()
    print(f"     элементов/уникальных: {total}; завершено: {done}; файлов в реестре: {files}; элементов с несколькими файлами: {dup}; "
          f"video.mp4 и .part на {a.name}: {on_vm}")
    check(j["state"] == "completed", "задание завершено")
    check(total.split("|")[0] == total.split("|")[1] == str(a.ids + 1), f"каждый из {a.ids + 1} ID записан ровно один раз")
    check(done == files and dup == "0", "файлов столько же, сколько завершённых материалов; дублей нет")
    check(on_vm[1] == "0", f"временных .part на {a.name} не осталось")
    print("ИТОГ:", "все проверки пройдены" if ok else "ЕСТЬ ПРОВАЛЫ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
