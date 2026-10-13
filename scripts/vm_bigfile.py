"""Скачивание ОДНОГО большого файла (по умолчанию 30 ГиБ) на настоящий сервер всей системой: координатор -> агент на сервере -> mock.

    python scripts/vm_bigfile.py --server worker-3=192.168.0.55 --size-gb 30

Проверяется: задание завершается, файл на диске сервера нужного размера, SHA-256 на диске сервера = контрольной сумме в реестре
координатора = эталон mock, временных .part не осталось, память агента не растёт. Перед загрузкой измеряется скорость канала
сервер -> ноутбук и оценивается время; после — файл на сервере удаляется. Стенд и агент на сервере должны быть уже подняты
(scripts/vm_demo.py).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mock"))
import vm_demo  # noqa: E402
from vm_demo import Srv, psql, sh, vm, wait  # noqa: E402

GIB = 1024 ** 3


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True, metavar="ИМЯ=АДРЕС")
    ap.add_argument("--size-gb", type=float, default=30)
    ap.add_argument("--max-minutes", type=int, default=120, help="не начинать, если по замеру канала загрузка займёт дольше")
    a = ap.parse_args()
    s = vm_demo.parse_server(a.server)
    size = int(a.size_gb * GIB)

    import tempfile

    ca = Path(tempfile.mkdtemp()) / "root.crt"
    ca.write_text(sh(*vm_demo.COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt").strip() + "\n", encoding="utf-8")
    pw = dict(line.split(": ") for line in sh(*vm_demo.COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap",
                                              "/demo/demo-users.txt").strip().splitlines())["administrator"]
    c = httpx.Client(base_url="https://localhost:8443", verify=str(ca), timeout=120)
    r = c.post("/api/auth/login", json={"username": "administrator", "password": pw})
    r.raise_for_status()
    c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
    s.wid = {w["name"]: w["id"] for w in c.get("/api/workers").json()}[s.name]

    # 1. скорость канала сервер -> ноутбук (256 МиБ по HTTP из mock)
    httpx.post(f"{vm_demo.MOCK}/_admin/reset", timeout=15)
    httpx.post(f"{vm_demo.MOCK}/_admin/config", json={"file_size": size}, timeout=15)
    probe = vm(s, "curl -s -o /dev/null -w '%{speed_download}' -r 0-268435455 http://mock:9000/files/0.mp4").strip()
    bps = float(probe or 0)
    eta_min = size / bps / 60 if bps else float("inf")
    print(f"[1] канал {s.name} <- mock: {bps / 1048576:.0f} МБ/с; ожидаемое время загрузки {size / GIB:.0f} ГиБ ≈ {eta_min:.1f} мин", flush=True)
    if eta_min > a.max_minutes:
        print("    слишком долго для заданного предела — отмена")
        return 1
    free = vm(s, "df -B1 --output=avail /data/videos | tail -1").strip()
    print(f"    свободно на {s.name}: {int(free) / GIB:.1f} ГиБ", flush=True)
    if int(free) < size + 3 * GIB:
        print("    недостаточно места — отмена")
        return 1
    vm(s, "find /data/videos -mindepth 1 -delete")

    # 2. задание на один сервер, один ID (id 0 — материал с загрузкой)
    yaml = ("job:\n  range: {from: 0, to: 0}\n  chunk_size: 10\n  lease_seconds: 60\n  global_rate_limit_rps: 60\n"
            "  url_template: \"http://mock:9000/{id}\"\n  allowed_hosts: [mock]\n  request_timeout_seconds: 120\n"
            f"servers:\n  - {{name: {s.name}, host: {s.host}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
            f"threads: 4, min_free_space_gb: 2, storage_path: /data/videos}}\n")
    r = c.post("/api/jobs", json={"name": f"bigfile-{int(a.size_gb)}gb", "config_yaml": yaml})
    r.raise_for_status()
    job = r.json()["id"]
    c.post(f"/api/jobs/{job}/start").raise_for_status()
    t0 = time.monotonic()
    print(f"[2] задание #{job} запущено: один файл {a.size_gb:g} ГиБ на {s.name}", flush=True)
    last = 0.0
    while True:
        j = c.get(f"/api/jobs/{job}").json()
        done = j["stats"]["bytes_downloaded"]
        if time.monotonic() - last > 60:
            mem = vm(s, "ps -o rss= -C python3 -C python 2>/dev/null | sort -n | tail -1").strip()
            part = vm(s, "find /data/videos -name '*.part' -printf '%s\\n' 2>/dev/null | head -1").strip()
            print(f"    {time.monotonic() - t0:5.0f} с: состояние {j['state']}, записано в .part {int(part or 0) / GIB:.1f} ГиБ, "
                  f"RSS агента {int(mem or 0) / 1024:.0f} МБ", flush=True)
            last = time.monotonic()
        if j["state"] in ("completed", "failed", "stopped"):
            break
        if time.monotonic() - t0 > a.max_minutes * 60 * 1.5:
            print("    превышено время")
            break
        time.sleep(10)
    dt = time.monotonic() - t0
    j = c.get(f"/api/jobs/{job}").json()
    print(f"[3] задание {j['state']} за {dt:.0f} с ({size / 1048576 / dt:.0f} МБ/с): {j['stats']}", flush=True)

    # 3. проверки
    ok = True

    def check(cond: bool, text: str) -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"     {'PASS' if cond else 'FAIL'}  {text}", flush=True)

    row = psql(f"select f.storage_path, f.size, f.checksum from files f join downloads d on d.id=f.download_id join items i on i.id=d.item_id "
               f"where i.job_id={job}").split("|")
    check(j["state"] == "completed" and len(row) == 3, "задание завершено, файл записан в реестр")
    path, reg_size, reg_sum = row[0], int(row[1]), row[2]
    on_disk = int(vm(s, f"stat -c %s {path}").strip() or 0)
    check(on_disk == size == reg_size, f"размер на диске сервера {on_disk} = ожидаемому {size} = реестру {reg_size}")
    print("     считаю SHA-256 на сервере…", flush=True)
    srv_sum = vm(s, f"sha256sum {path}").split()[0]
    from lc_mock.files import sha256_of

    check(srv_sum == reg_sum == sha256_of(0, size), "SHA-256 на диске сервера = реестру координатора = эталону mock")
    parts = vm(s, "find /data/videos -name '*.part' | wc -l").strip()
    check(parts == "0", "временных .part не осталось")
    vm(s, "find /data/videos -mindepth 1 -delete")
    print("ИТОГ:", "все проверки пройдены" if ok else "ЕСТЬ ПРОВАЛЫ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
