"""Реальный kinescope.io, несколько агентов одновременно: задание на настоящих серверах (ВМ), политика open_streams.

    docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml up -d
    python scripts/vm_kinescope.py --server worker-1=192.168.0.91 --server worker-2=192.168.0.32 --server worker-3=192.168.0.55

Диапазон — вокруг известного открытого материала (по умолчанию 200673499 ± 60), скорость ограничена (по умолчанию 3 запроса в секунду на всё задание).
Скачиваются только материалы, которые сервис открыто отдаёт анонимному клиенту (HLS без шифрования/DRM); 401/403/DRM/шифрование —
отказ без обхода. Проверяется: все агенты брали блоки, файлы на дисках серверов целые (сигнатура MP4, SHA-256 = реестру).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vm_demo  # noqa: E402
from vm_demo import Srv, psql, vm, wait  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", action="append", required=True, metavar="ИМЯ=АДРЕС")
    ap.add_argument("--around", type=int, default=200673499, help="известный открытый материал")
    ap.add_argument("--span", type=int, default=60, help="сколько ID в каждую сторону")
    ap.add_argument("--rps", type=float, default=3.0, help="общий лимит запросов в секунду")
    ap.add_argument("--chunk", type=int, default=10)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--max-height", type=int, default=360)
    a = ap.parse_args()
    servers = [vm_demo.parse_server(t) for t in a.server]
    c = vm_demo.admin_client()
    ok = True

    def check(cond: bool, text: str) -> None:
        nonlocal ok
        ok &= bool(cond)
        print(f"     {'PASS' if cond else 'FAIL'}  {text}", flush=True)

    byname = {w["name"]: w for w in c.get("/api/workers").json()}
    for s in servers:
        s.wid = byname[s.name]["id"]
        clean = vm_demo.clean_storage
        clean(s)
    check(all(byname[s.name]["status"] == "online" for s in servers), "все агенты online: " + ", ".join(s.name for s in servers))
    lo, hi = a.around - a.span, a.around + a.span
    lines = "".join(f"  - {{name: {s.name}, host: {s.host}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
                    f"threads: {a.threads}, min_free_space_gb: 2, storage_path: /data/videos}}\n" for s in servers)
    yaml = (f"job:\n  range: {{from: {lo}, to: {hi}}}\n  chunk_size: {a.chunk}\n  lease_seconds: 60\n  global_rate_limit_rps: {a.rps}\n"
            f"  request_timeout_seconds: 30\n  hls_max_height: {a.max_height}\n  max_retries: 3\nservers:\n{lines}")
    r = c.post("/api/jobs", json={"name": f"kinescope-{len(servers)}-agents", "config_yaml": yaml})
    r.raise_for_status()
    job = r.json()["id"]
    cfg = c.get(f"/api/jobs/{job}").json()
    print(f"[1] задание #{job}: реальный kinescope.io, ID {lo}…{hi} ({hi - lo + 1} ID), {len(servers)} агента(ов) одновременно, "
          f"лимит {a.rps:g} запр./с", flush=True)
    c.post(f"/api/jobs/{job}/start").raise_for_status()
    t0 = time.monotonic()
    last = 0.0
    while True:
        j = c.get(f"/api/jobs/{job}").json()
        if time.monotonic() - last > 20:
            print(f"    {time.monotonic() - t0:4.0f} с: {j['state']}, обработано {j['stats']['processed']}/{j['stats']['total_ids']}, "
                  f"найдено {j['stats']['found']}, загружено {j['stats']['downloaded']}", flush=True)
            last = time.monotonic()
        if j["state"] in ("completed", "failed", "stopped") or time.monotonic() - t0 > 1200:
            break
        time.sleep(5)
    j = c.get(f"/api/jobs/{job}").json()
    print(f"[2] задание {j['state']} за {time.monotonic() - t0:.0f} с: {j['stats']}", flush=True)
    check(j["state"] == "completed", "задание завершено")

    per = psql(f"select w.name, count(*) from range_chunks c join workers w on w.id=c.leased_by where c.job_id={job} and c.status='done' group by 1 order by 1")
    got = dict(line.split("|") for line in per.splitlines()) if per else {}
    print("     блоков по агентам: " + ", ".join(f"{k}: {v}" for k, v in got.items()), flush=True)
    check(len(got) >= 3, f"в работе участвовало агентов: {len(got)} (требуется ≥ 3)")
    st = psql(f"select status, count(*) from items where job_id={job} group by 1 order by 1")
    print("     статусы ID: " + ", ".join(f"{k}={v}" for k, v in (line.split("|") for line in st.splitlines())), flush=True)
    check(int(psql(f"select count(*) from items where job_id={job}")) == hi - lo + 1, f"все {hi - lo + 1} ID записаны ровно по одному разу")
    failed = psql(f"select external_id, reason_code from items where job_id={job} and status='failed'")
    check(not failed, "окончательных ошибок нет" + (f" (есть: {failed})" if failed else ""))
    forb = psql(f"select count(*), coalesce(max(attempts),0) from items where job_id={job} and status='forbidden'")
    print(f"     запрещённых сервисом (403/401): {forb.split('|')[0]}, максимум попыток на ID: {forb.split('|')[1]} (без обхода, один запрос)", flush=True)

    rows = psql(f"select i.external_id, w.name, f.storage_path, f.size, f.checksum, coalesce(mm.title,'') from items i "
                f"join downloads d on d.item_id=i.id join files f on f.download_id=d.id left join workers w on w.name=f.server_name "
                f"left join media_metadata mm on mm.item_id=i.id where i.job_id={job} and i.status='completed' order by 1, 3").splitlines()
    print(f"[3] скачано файлов в реестре: {len(rows)}", flush=True)
    by = {s.name: s for s in servers}
    good = 0
    for row in rows:
        ext, srv, path, size, sha, title = row.split("|", 5)
        s = by.get(srv)
        if s is None:
            continue
        out = vm(s, f"s=$(stat -c %s '{path}'); sig=$(dd if='{path}' bs=1 skip=4 count=4 2>/dev/null); h=$(sha256sum '{path}' | cut -d' ' -f1); echo \"$s $sig $h\"").split()
        okf = len(out) == 3 and out[0] == size and out[1] == "ftyp" and out[2] == sha
        good += okf
        print(f"     {'✓' if okf else '✗'} ID {ext} на {srv}: {int(size) / 1048576:.1f} МБ, {path.rsplit('/', 1)[-1]}, «{title[:50]}»", flush=True)
    check(rows and good == len(rows), f"все {len(rows)} файлов целые: размер, сигнатура MP4 (ftyp), SHA-256 = реестру")
    check(not any(vm(s, "find /data/videos -name '*.part' | wc -l").strip() != "0" for s in servers), "временных .part нет")
    print("ИТОГ:", "все проверки пройдены" if ok else "ЕСТЬ ПРОВАЛЫ")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
