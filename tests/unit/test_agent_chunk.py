from datetime import datetime, timedelta, timezone
from pathlib import Path

from lc_agent.downloader import remove_item_dir
from lc_agent.runner import ChunkCtx
from lc_common.schemas import LeasedChunk

NOW = datetime(2026, 10, 11, tzinfo=timezone.utc)


def chunk(**kw):
    base = dict(chunk_id=1, job_id=1, range_start=100, range_end=109, next_id=102, attempt=2, leased_at=NOW,
                lease_expires_at=NOW + timedelta(seconds=30))
    return LeasedChunk(**{**base, **kw})


def test_ids_skip_confirmed_and_start_at_checkpoint():
    ctx = ChunkCtx(chunk(done_ids=[103, 105, 109]))
    assert ctx.ids == [102, 104, 106, 107, 108]


def test_ids_without_done_list():
    assert ChunkCtx(chunk()).ids == list(range(102, 110))


def test_retry_chunk_ids_respect_done_list():
    ctx = ChunkCtx(chunk(retry_ids=[101, 103, 104, 108], done_ids=[104]))
    assert ctx.ids == [103, 108]


def test_checkpoint_never_precedes_chunk_next_id():
    ctx = ChunkCtx(chunk())
    ctx.pending_dl = {101}
    assert ctx.checkpoint == 102


def test_remove_item_dir_deletes_only_that_item(tmp_path):
    for i in (200673499, 200673500):
        d = tmp_path / "200" / str(i)
        d.mkdir(parents=True)
        (d / "video.mp4").write_bytes(b"x")
        (d / "metadata.json").write_text("{}", encoding="utf-8")
    assert remove_item_dir(tmp_path, 200673499) == 2
    assert not (tmp_path / "200" / "200673499").exists() and (tmp_path / "200" / "200673500" / "video.mp4").exists()
    assert remove_item_dir(tmp_path, 200673499) == 0                           # повтор безопасен


async def test_heavy_file_work_does_not_block_the_event_loop(tmp_path):
    """Регрессия: SHA-256 файла в сотни МБ и fsync считались в цикле событий, heartbeat опаздывал и сервер мигал «нет связи»."""
    import asyncio
    import time

    from lc_agent import downloader

    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (64 * 1024 * 1024))
    gaps = []

    async def ticker():
        last = time.monotonic()
        for _ in range(60):
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    t = asyncio.create_task(ticker())
    sha = await asyncio.to_thread(downloader._sha_of, big)
    with open(tmp_path / "w.bin", "wb") as f:
        f.write(b"y" * 1024)
        await asyncio.to_thread(downloader._flush_to_disk, f)
    await t
    assert sha.hexdigest() and max(gaps) < 0.5          # цикл событий жив, пока файл хешируется и сбрасывается на диск
