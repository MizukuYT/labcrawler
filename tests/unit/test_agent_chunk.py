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
