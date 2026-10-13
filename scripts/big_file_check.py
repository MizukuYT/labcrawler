"""Загрузка одного большого файла (по умолчанию 4 ГиБ; аргумент — размер в ГиБ) настоящим загрузчиком агента: память, контрольная сумма, время."""
import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in ("common", "agent", "mock", "."):
    sys.path.insert(0, str(ROOT / p))

import httpx  # noqa: E402
import psutil  # noqa: E402

from lc_agent.checker import CheckCfg, DownloadPlan  # noqa: E402
from lc_agent.downloader import download  # noqa: E402
from lc_agent.ratelimit import Limiters  # noqa: E402
from lc_mock.files import sha256_of  # noqa: E402

SIZE = int(float(sys.argv[1]) * 1024 ** 3) if len(sys.argv) > 1 else 4 * 1024 ** 3      # размер в ГиБ: python scripts/big_file_check.py 30


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def main():
    port = free_port()
    mock = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "lc_mock.server:app", "--host", "127.0.0.1", "--port", str(port),
                             "--log-level", "error", "--no-access-log"], cwd=str(ROOT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                httpx.get(f"{mock}/_admin/health", timeout=1)
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        httpx.post(f"{mock}/_admin/config", json={"file_size": SIZE})
        me = psutil.Process(os.getpid())
        peak = [0]
        stop = threading.Event()

        def watch():
            while not stop.is_set():
                peak[0] = max(peak[0], me.memory_info().rss)
                time.sleep(0.2)

        threading.Thread(target=watch, daemon=True).start()
        plan = DownloadPlan(item_id=77, url=f"{mock}/files/77.mp4", mime="video/mp4", size=SIZE, etag=f'"77-{SIZE}"',
                            accept_ranges=True, title="big")
        cfg = CheckCfg(url_template="http://x/{id}", allowed_hosts=["127.0.0.1"], retry_base=0.01, retry_max=0.05, timeout=60)
        out = Path(os.environ["TEMP"]) / "bigfile_out"
        out.mkdir(exist_ok=True)

        async def nosleep(_):
            return None

        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=120) as c:
            r = await download(plan, out, {"source_url": "http://kinescope.io/77", "discovered_at": "2026-10-12T00:00:00+00:00"},
                               client=c, limiters=Limiters.create(1000, 1000), cfg=cfg, sleep=nosleep, server="w1")
        dt = time.perf_counter() - t0
        stop.set()
        f = Path(r.path)
        print("размер на диске:", f.stat().st_size == SIZE, f.stat().st_size)
        t1 = time.perf_counter()
        expected = sha256_of(77, SIZE)
        print("sha256 совпал с эталоном:", r.sha256 == expected, "(эталон считался %.0f с)" % (time.perf_counter() - t1))
        print("время загрузки: %.0f с, %.0f МБ/с" % (dt, SIZE / 1048576 / dt))
        print("пиковая память процесса: %.0f МБ" % (peak[0] / 1048576))
        print(".part остался:", any(out.rglob("*.part")))
        for p in out.rglob("*"):
            if p.is_file():
                p.unlink()
    finally:
        proc.kill()


asyncio.run(main())
