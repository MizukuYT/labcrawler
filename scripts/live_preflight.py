"""Разовая предпроверка одного ID на реальном сервисе: страница + текстовые плейлисты (видеоданные не скачиваются).

    python scripts/live_preflight.py 200673499
"""
import asyncio
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
for sub in ("common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

from lc_agent.checker import CheckCfg, check_id  # noqa: E402
from lc_agent.ratelimit import Limiters  # noqa: E402
from lc_coordinator.config import JobConfig  # noqa: E402


async def main(i: int) -> None:
    job = JobConfig.load_yaml("job:\n  threads: 1\nservers: []\n").job      # значения по умолчанию для kinescope.io
    cfg = CheckCfg(url_template=job.url_template, allowed_hosts=job.allowed_hosts, download_policy=job.download_policy,
                   timeout=30)
    print("политика:", cfg.download_policy, "| разрешённые хосты:", cfg.allowed_hosts)
    async with httpx.AsyncClient() as c:
        out = await check_id(c, i, cfg, Limiters.create(2, 2, 4))
    r = out.result
    print("статус:", r.status, "| причина:", r.reason_code, "| http:", r.http_status)
    print("название:", r.title)
    if out.plan:
        p = out.plan
        print("план: вид", p.kind, "| качество", p.height, "p | длительность", round(p.duration or 0), "с | оценка размера",
              round((p.size or 0) / 1024 / 1024, 1), "МБ")
        for t in p.tracks:
            print("  дорожка", t["name"], t["kind"], "| запросов:", len(t["chunks"]), "| размер:", t["total"])


asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 200673499))
