"""Профиль приёма одного батча результатов: число и длительность SQL-запросов (для настройки производительности)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("", "common", "coordinator", "agent", "mock"):
    sys.path.insert(0, str(ROOT / sub))

from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from lc_common.schemas import ItemResult  # noqa: E402
from lc_coordinator import models as m  # noqa: E402
from lc_coordinator.config import JobConfig  # noqa: E402
from lc_coordinator.services import ingest, leasing  # noqa: E402
from lc_coordinator.services import jobs as jobsvc  # noqa: E402

URL = "postgresql+psycopg://lc:lc@localhost:5433/lc_test"


def main() -> None:
    eng = create_engine(URL)
    with eng.connect() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
        c.commit()
    m.Base.metadata.create_all(eng)
    yaml = ("job:\n  range: {from: 0, to: 99999}\n  chunk_size: 5000\n  threads: 4\nservers:\n"
            "  - {name: w1, host: h, ssh_user: u, ssh_key: /k, storage_path: /data, threads: 2}\n")
    with Session(eng) as s:
        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(yaml), user=None)
        jobsvc.start(s, job.id)
        w = s.query(m.Worker).one()
        ch = leasing.lease(s, w.id)
        s.commit()
        wid, cid, attempt = w.id, ch.chunk_id, ch.attempt
    stmts: list[tuple[str, float]] = []
    t_start = {}

    @event.listens_for(eng, "before_cursor_execute")
    def _b(conn, cur, st, params, ctx, many):
        t_start["t"] = time.perf_counter()

    @event.listens_for(eng, "after_cursor_execute")
    def _a(conn, cur, st, params, ctx, many):
        stmts.append((st.strip().split("\n")[0][:70] + (" [many]" if many else ""), time.perf_counter() - t_start["t"]))

    for round_no in range(3):
        base = round_no * 500
        items = []
        for i in range(base, base + 500):
            if i % 10 == 0:
                items.append(ItemResult(external_id=i, status="completed", http_status=200, attempts=1, title=f"v{i}", size=1000,
                                        mime="video/mp4", checksum="ab" * 32, download_attempt=1,
                                        local_path=f"/data/{str(i)[:3]}/{i}/video.mp4", bytes_done=1000))
            else:
                items.append(ItemResult(external_id=i, status="not_found", http_status=404, attempts=1))
        stmts.clear()
        t0 = time.perf_counter()
        with Session(eng) as s:
            w = s.get(m.Worker, wid)
            from lc_common.schemas import ProgressReq
            ingest.save_progress(s, w, ProgressReq(chunk_id=cid, attempt=attempt, next_id=base + 500, items=items))
            t_commit = time.perf_counter()
            s.commit()
        total = time.perf_counter() - t0
        print(f"раунд {round_no}: всего {total * 1000:.0f} мс, commit {1000 * (time.perf_counter() - t_commit):.0f} мс, "
              f"запросов {len(stmts)}, в SQL {1000 * sum(d for _, d in stmts):.0f} мс")
    for st, d in sorted(stmts, key=lambda x: -x[1])[:8]:
        print(f"  {d * 1000:7.1f} мс  {st}")


if __name__ == "__main__":
    main()
