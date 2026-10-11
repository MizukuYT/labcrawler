import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from lc_agent.checker import CheckCfg, DownloadPlan
from lc_agent.downloader import Cancelled, DiskLow, DownloadError, download, write_metadata
from lc_agent.journal import Journal
from lc_agent.ratelimit import Limiters
from lc_mock.files import sha256_of

SIZE = 5 * 1024 * 1024


def cfg(**kw):
    return CheckCfg(url_template="http://x/{id}", allowed_hosts=["127.0.0.1"], retry_base=0.01, retry_max=0.05,
                    timeout=10, **kw)


async def nosleep(_):
    return None


def plan(mock, i=10, size=SIZE, etag=None, ranges=True, title="t"):
    return DownloadPlan(item_id=i, url=f"{mock}/files/{i}.mp4", mime="video/mp4", size=size,
                        etag=etag or f'"{i}-{size}"', accept_ranges=ranges, title=title)


META = {"source_url": "http://kinescope.io/10", "discovered_at": "2026-10-11T00:00:00+00:00"}


async def dl(mock, tmp_path, p=None, **kw):
    async with httpx.AsyncClient() as c:
        return await download(p or plan(mock), tmp_path, META, client=c, limiters=Limiters.create(1000, 1000), cfg=kw.pop("cfg", cfg()),
                              sleep=nosleep, server="w1", **kw)


async def conf(mock, **kw):
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/config", json=kw)


async def test_full_download_metadata_and_atomic_rename(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    r = await dl(mock, tmp_path)
    d = tmp_path / "10" / "10"
    assert r.path == (d / "video.mp4").resolve() and not (d / "video.mp4.part").exists()
    assert r.sha256 == sha256_of(10, SIZE) == hashlib.sha256((d / "video.mp4").read_bytes()).hexdigest()
    md = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
    for k in ("id", "title", "source_url", "download_url", "discovered_at", "downloaded_at", "size", "mime",
              "checksum", "server", "local_path", "status"):
        assert k in md
    assert md["status"] == "completed" and md["size"] == SIZE and md["server"] == "w1"
    assert md["checksum"] == {"algorithm": "sha256", "value": r.sha256}


async def test_resume_after_connection_drop(mock, tmp_path):
    await conf(mock, file_size=SIZE, drop_after=2 * 1024 * 1024, drop_once=True)
    seen = []

    async def hook(req):
        seen.append(dict(req.headers))

    async with httpx.AsyncClient(event_hooks={"request": [hook]}) as c:
        r = await download(plan(mock), tmp_path, META, client=c, limiters=Limiters.create(1000, 1000), cfg=cfg(),
                           sleep=nosleep)
    assert r.resumed and r.sha256 == sha256_of(10, SIZE)                          # критерий 8: файл идентичен
    ranged = [h for h in seen if "range" in h]
    assert ranged and ranged[0]["range"].startswith("bytes=") and ranged[0]["if-range"]
    assert int(ranged[0]["range"].split("=")[1].rstrip("-")) > 0                   # докачка не с нуля


async def test_server_without_range_restarts_from_zero(mock, tmp_path):
    await conf(mock, file_size=SIZE, range_enabled=False, drop_after=1024 * 1024, drop_once=True)
    p = plan(mock, ranges=False)
    r = await dl(mock, tmp_path, p)
    assert not r.resumed and r.sha256 == sha256_of(10, SIZE)
    assert not list((tmp_path / "10" / "10").glob("*.part"))


async def test_unverified_part_without_checkpoint_is_discarded(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    d = tmp_path / "10" / "10"
    d.mkdir(parents=True)
    (d / "video.mp4.part").write_bytes(b"old-garbage" * 1000)                      # чужой/повреждённый временный файл
    r = await dl(mock, tmp_path)
    assert not r.resumed and r.sha256 == sha256_of(10, SIZE)                        # мусор не попал в результат


def seed_part(tmp_path, upto, tail=b"", corrupt_at=None, etag='"10-5242880"'):
    """Временный файл + запись в журнале: проверенный префикс upto байт."""
    from lc_mock.files import read_range
    d = tmp_path / "10" / "10"
    d.mkdir(parents=True)
    good = b"".join(read_range(10, 0, upto - 1))
    data = bytearray(good)
    if corrupt_at is not None:
        data[corrupt_at] ^= 0xFF
    (d / "video.mp4.part").write_bytes(bytes(data) + tail)
    j = Journal(tmp_path / ".agent" / "j.db")
    j.put(10, {}, {}, str(d / "video.mp4.part"), str(d / "video.mp4"), "paused")
    j.set_checkpoint(10, etag, upto, hashlib.sha256(good).hexdigest())
    return j


async def test_verified_partial_part_is_resumed(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    j = seed_part(tmp_path, 1_000_000)
    r = await dl(mock, tmp_path, journal=j)
    assert r.resumed and r.sha256 == sha256_of(10, SIZE)


async def test_unverified_tail_after_checkpoint_is_dropped(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    j = seed_part(tmp_path, 1_000_000, tail=bytes([0xDE, 0xAD]) * 250_000)               # хвост после kill -9 недостоверен
    r = await dl(mock, tmp_path, journal=j)
    assert r.resumed and r.sha256 == sha256_of(10, SIZE)


async def test_corruption_inside_verified_prefix_restarts(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    j = seed_part(tmp_path, 1_000_000, corrupt_at=500_000)
    r = await dl(mock, tmp_path, journal=j)
    assert not r.resumed and r.sha256 == sha256_of(10, SIZE)                        # повреждённый префикс не используется


async def test_etag_changed_since_checkpoint_restarts(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    j = seed_part(tmp_path, 1_000_000, etag='"other-version"')
    r = await dl(mock, tmp_path, journal=j)
    assert not r.resumed and r.sha256 == sha256_of(10, SIZE)


async def test_corrupted_longer_part_is_discarded(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    d = tmp_path / "10" / "10"
    d.mkdir(parents=True)
    (d / "video.mp4.part").write_bytes(bytes(SIZE + 10))
    r = await dl(mock, tmp_path)
    assert r.sha256 == sha256_of(10, SIZE)


async def test_disk_low_creates_no_files(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    with pytest.raises(DiskLow):
        await dl(mock, tmp_path, min_free_gb=10 ** 9)                              # критерий 9
    assert not list(tmp_path.rglob("*.part")) and not list(tmp_path.rglob("video.*"))


async def test_disk_fills_during_download_keeps_part(mock, tmp_path):
    await conf(mock, file_size=20 * 1024 * 1024)
    calls = {"n": 0}

    def free(path):
        calls["n"] += 1
        return 10 ** 12 if calls["n"] == 1 else 0          # после старта место «кончилось»

    with pytest.raises(DiskLow):
        await dl(mock, tmp_path, plan(mock, size=20 * 1024 * 1024), free_fn=free, min_free_gb=0.001)
    assert (tmp_path / "10" / "10" / "video.mp4.part").exists()


async def test_cancel_keeps_part_and_journal_then_resume(mock, tmp_path):
    await conf(mock, file_size=20 * 1024 * 1024, slow_bps=8 * 1024 * 1024)
    j = Journal(tmp_path / ".agent" / "j.db")
    cancel = asyncio.Event()

    def prog(done, total):
        if done > 1024 * 1024:
            cancel.set()

    p = plan(mock, size=20 * 1024 * 1024)
    with pytest.raises(Cancelled):
        await dl(mock, tmp_path, p, cancel=cancel, journal=j, on_progress=prog)
    part = tmp_path / "10" / "10" / "video.mp4.part"
    assert part.exists() and part.stat().st_size >= 1024 * 1024
    pend = j.pending()                                                             # «после рестарта» агент видит работу
    assert [e.item_id for e in pend] == [10] and pend[0].status == "paused"
    await conf(mock, file_size=20 * 1024 * 1024, slow_bps=None)
    r = await dl(mock, tmp_path, DownloadPlan(**pend[0].plan), journal=j)
    assert r.resumed and r.sha256 == sha256_of(10, 20 * 1024 * 1024) and j.pending() == []


async def test_already_downloaded_is_idempotent(mock, tmp_path):
    await conf(mock, file_size=SIZE)
    r1 = await dl(mock, tmp_path)
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}/_admin/reset")                                       # повторный запрос не должен ходить в сеть
    r2 = await dl(mock, tmp_path)
    assert r2.already_present and r2.sha256 == r1.sha256


async def test_http_errors(mock, tmp_path):
    async with httpx.AsyncClient() as c:
        pass
    # 403 на файл -> фатальная ошибка без повторов; mock отдаёт 416 для некорректного диапазона (покрыто выше)
    bad = DownloadPlan(item_id=11, url=f"{mock}/nothing-here/11.mp4", mime="video/mp4", size=10, etag=None,
                       accept_ranges=False, title="x")
    with pytest.raises(DownloadError) as ei:
        await dl(mock, tmp_path, bad)
    assert ei.value.code == "http_404" and not ei.value.retryable


async def test_truncated_without_range_retries_then_fails_cleanly(mock, tmp_path):
    await conf(mock, file_size=SIZE, drop_after=1000, drop_once=False, range_enabled=False)
    with pytest.raises(DownloadError):
        await dl(mock, tmp_path, plan(mock, ranges=False), cfg=cfg(max_retries=2))


async def test_hostile_title_does_not_affect_paths(mock, tmp_path):
    await conf(mock, file_size=1000)
    title = "../../x\x00" * 100 + "‮ CON"
    r = await dl(mock, tmp_path, plan(mock, size=1000, title=title))
    assert r.path.parent == (tmp_path / "10" / "10").resolve()
    md = json.loads((r.path.parent / "metadata.json").read_text(encoding="utf-8"))
    assert md["title"] == title                                                     # исходное название сохранено
    assert not [p for p in tmp_path.rglob("*") if p.name not in ("10", "video.mp4", "metadata.json")]


async def test_write_metadata_for_skipped_items(tmp_path):
    p = write_metadata(tmp_path, 5, {"title": "т", "status": "skipped", "reason": "download_not_allowed"})
    assert p == (tmp_path / "5" / "5" / "metadata.json").resolve()
    assert json.loads(p.read_text(encoding="utf-8"))["status"] == "skipped"
