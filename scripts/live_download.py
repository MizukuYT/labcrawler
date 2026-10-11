"""Реальная загрузка одного материала с kinescope.io тем же кодом, что использует агент (политика open_streams).

    python scripts/live_download.py 200673499 --max-height 360 --out live-downloads

Скачивается только то, что сервис открыто отдаёт анонимному клиенту (HLS VOD без шифрования/DRM). 401/403, шифрование,
DRM и прямой эфир — отказ без обхода. Лимит запросов консервативный (по умолчанию 4 запр./с).
"""
import argparse
import asyncio
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
for sub in ("common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

from lc_agent.checker import CheckCfg, check_id  # noqa: E402
from lc_agent.downloader import download  # noqa: E402
from lc_agent.journal import Journal  # noqa: E402
from lc_agent.ratelimit import Limiters  # noqa: E402
from lc_coordinator.config import JobConfig  # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("id", type=int)
    ap.add_argument("--max-height", type=int, default=None)
    ap.add_argument("--out", default="live-downloads")
    ap.add_argument("--rps", type=float, default=4.0)
    a = ap.parse_args()
    job = JobConfig.load_yaml("job:\n  threads: 1\nservers: []\n").job
    cfg = CheckCfg(url_template=job.url_template, allowed_hosts=job.allowed_hosts, download_policy=job.download_policy,
                   hls_max_height=a.max_height, timeout=60, max_retries=4)
    limiters = Limiters.create(a.rps, a.rps, 4)
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=60) as c:
        out = await check_id(c, a.id, cfg, limiters)
        r = out.result
        print(f"проверка: {r.status} {r.reason_code or ''} | {r.title}")
        if not out.plan:
            print("скачивание не разрешено политикой/сервисом — файл не создан (без обходов)")
            return 2
        p = out.plan
        print(f"план: {p.height}p, {round((p.duration or 0) / 60)} мин, ~{round((p.size or 0) / 1024 / 1024)} МБ, дорожек {len(p.tracks)}")
        t0 = time.monotonic()
        last = [0.0]

        def prog(done, total):
            if time.monotonic() - last[0] > 5:
                last[0] = time.monotonic()
                print(f"  {done / 1024 / 1024:7.1f} / {(total or 0) / 1024 / 1024:.0f} МБ", flush=True)

        meta = {"source_url": r.source_url, "discovered_at": r.discovered_at.isoformat() if r.discovered_at else None}
        res = await download(p, out_dir, meta, client=c, limiters=limiters, cfg=cfg, min_free_gb=1, server="live",
                             on_progress=prog, journal=Journal(out_dir / ".journal.db"))
    el = time.monotonic() - t0
    head = res.path.read_bytes()[:12]
    print(f"готово за {el:.0f} с: {res.path} | {res.size / 1024 / 1024:.1f} МБ | sha256 {res.sha256[:16]}…")
    print("сигнатура MP4 (ftyp):", b"ftyp" in head)
    d = res.path.parent
    print("файлы:", sorted(x.name for x in d.iterdir()))
    return 0


sys.exit(asyncio.run(main()))
