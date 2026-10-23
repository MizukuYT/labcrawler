"""Политика open_streams: загрузка открыто отдаваемого HLS-потока (формат как у реального сервиса) и отказ во всех
остальных случаях — без обхода защиты (раздел 7 и критерий 16 спецификации)."""
import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from lc_agent import hls
from lc_agent.checker import CheckCfg, DownloadPlan, check_id
from lc_agent.downloader import Cancelled, DiskLow, DownloadError, download
from lc_agent.journal import Journal
from lc_agent.ratelimit import Limiters
from lc_mock import hlsgen
from lc_mock.files import read_range, sha256_of

ID = 5                                     # по умолчанию: найден, прямой ссылки на файл нет — только поток HLS
SEG, SEGB, INITB = 12, 20000, 800


def cfg(mock, policy="open_streams", **kw):
    return CheckCfg(url_template=f"{mock}/{{id}}", allowed_hosts=["127.0.0.1"], retry_base=0.01, retry_max=0.05,
                    timeout=10, download_policy=policy, **kw)


async def nosleep(_):
    return None


def lim():
    return Limiters.create(1000, 1000, 64)


async def post(mock, path, body):
    async with httpx.AsyncClient() as c:
        await c.post(f"{mock}{path}", json=body)


async def stats(mock):
    async with httpx.AsyncClient() as c:
        return (await c.get(f"{mock}/_admin/stats")).json()


async def preflight(mock, policy="open_streams", **kw):
    async with httpx.AsyncClient() as c:
        return await check_id(c, ID, cfg(mock, policy, **kw), lim(), sleep=nosleep)


async def dl(mock, tmp_path, plan, **kw):
    async with httpx.AsyncClient() as c:
        return await download(plan, tmp_path, {"source_url": f"{mock}/{ID}"}, client=c, limiters=lim(), cfg=cfg(mock),
                              sleep=nosleep, server="w1", **kw)


def expected_track_sha(track, q=720, sizes=None):
    size = hlsgen.asset_size(SEG, SEGB, INITB)
    return sha256_of(hlsgen.track_fid(ID, track, q), size)


async def test_open_stream_is_planned_without_touching_segments(mock):
    out = await preflight(mock)
    r = out.result
    assert r.status == "download_queued" and out.plan.kind == "hls"
    assert [t["name"] for t in out.plan.tracks] == ["video", "audio"] and out.plan.height == 720
    assert r.download_url.endswith("/master.m3u8") and r.mime == "video/mp4" and r.size == out.plan.size > 0
    st = await stats(mock)
    assert st["by_kind"].get("asset", 0) == 0 and st["by_kind"].get("hls", 0) == 3       # только текстовые плейлисты


async def test_explicit_only_policy_still_skips(mock):
    out = await preflight(mock, "explicit_only")
    assert (out.result.status, out.result.reason_code) == ("skipped", "download_not_allowed") and out.plan is None
    assert (await stats(mock))["by_kind"].get("hls", 0) == 0


async def test_full_hls_download_tracks_checksums_and_metadata(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)                                # без ffmpeg: дорожки рядом
    out = await preflight(mock)
    res = await dl(mock, tmp_path, out.plan)
    d = tmp_path / "5" / "5"
    assert res.path == (d / "video.mp4").resolve()
    assert res.sha256 == expected_track_sha("video") == hashlib.sha256((d / "video.mp4").read_bytes()).hexdigest()
    assert (d / "audio.mp4").exists()
    md = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
    assert md["status"] == "completed" and md["hls"]["muxed"] is False and md["hls"]["height"] == 720
    assert {t["role"] for t in md["hls"]["tracks"]} == {"video", "audio"}
    assert md["hls"]["tracks"][1]["sha256"] == expected_track_sha("audio")
    assert not list(d.glob("*.part")) and not list(d.glob("*.track-*"))                  # временных файлов не осталось


async def test_mux_invoked_with_copy_and_no_shell(mock, tmp_path, monkeypatch):
    captured = {}

    class FakeProc:
        returncode = 0

        async def wait(self):
            Path(captured["args"][-1]).write_bytes(b"muxed")
            return 0

    async def fake_exec(*args, **kw):
        captured["args"], captured["kw"] = list(args), kw
        return FakeProc()

    monkeypatch.setattr(hls, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    out = await preflight(mock)
    res = await dl(mock, tmp_path, out.plan)
    a = captured["args"]
    assert a[0] == "/usr/bin/ffmpeg" and "-c" in a and a[a.index("-c") + 1] == "copy"       # перепаковка без перекодирования
    assert "shell" not in captured["kw"]
    d = tmp_path / "5" / "5"
    assert (d / "video.mp4").read_bytes() == b"muxed" and not (d / "audio.mp4").exists()
    assert json.loads((d / "metadata.json").read_text(encoding="utf-8"))["hls"]["muxed"] is True
    assert not list(d.glob("*.track-*")) and res.sha256 == hashlib.sha256(b"muxed").hexdigest()


async def test_ffmpeg_failure_falls_back_to_separate_tracks(mock, tmp_path, monkeypatch):
    async def bad_mux(*a, **k):
        return False

    monkeypatch.setattr(hls, "mux_tracks", bad_mux)
    out = await preflight(mock)
    await dl(mock, tmp_path, out.plan)
    assert (tmp_path / "5" / "5" / "video.mp4").exists() and (tmp_path / "5" / "5" / "audio.mp4").exists()


async def test_no_spoofed_headers_are_sent(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    seen = []

    async def hook(req):
        seen.append({k.lower(): v for k, v in req.headers.items()})

    async with httpx.AsyncClient(event_hooks={"request": [hook]}) as c:
        out = await check_id(c, ID, cfg(mock), lim(), sleep=nosleep)
        await download(out.plan, tmp_path, {}, client=c, limiters=lim(), cfg=cfg(mock), sleep=nosleep)
    assert len(seen) > 20
    for h in seen:
        assert "referer" not in h and "origin" not in h and "cookie" not in h and "authorization" not in h
        assert h["user-agent"].startswith("labcrawler/")                                  # честный User-Agent


async def test_resume_after_cancel_continues_from_checkpoint(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    await post(mock, "/_admin/config", {"hls_segments": 400, "hls_segment_bytes": 20000})   # ≈ 8 МБ на дорожку
    out = await preflight(mock)
    j = Journal(tmp_path / ".agent" / "j.db")
    cancel = asyncio.Event()

    def prog(done, total):
        if done > 5 * 1024 * 1024:
            cancel.set()

    with pytest.raises(Cancelled):
        await dl(mock, tmp_path, out.plan, journal=j, cancel=cancel, on_progress=prog)
    part = list((tmp_path / "5" / "5").glob("*.part"))
    assert part and part[0].stat().st_size > 1024 * 1024
    pend = j.pending()[0]
    assert pend.etag.startswith(out.plan.fingerprint) and pend.bytes_ok > 0
    before = (await stats(mock))["by_kind"].get("asset", 0)
    res = await dl(mock, tmp_path, DownloadPlan(**pend.plan), journal=j)
    assert res.resumed
    size = hlsgen.asset_size(400, 20000, INITB)
    assert res.sha256 == sha256_of(hlsgen.track_fid(ID, "video", 720), size)
    made = (await stats(mock))["by_kind"].get("asset", 0) - before
    assert made < 2 * 401 - 100                                                          # уже скачанное заново не запрашивалось
    assert j.pending() == []


async def test_corrupted_prefix_is_not_resumed(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    await post(mock, "/_admin/config", {"hls_segments": 400, "hls_segment_bytes": 20000})
    out = await preflight(mock)
    j = Journal(tmp_path / ".agent" / "j.db")
    cancel = asyncio.Event()
    with pytest.raises(Cancelled):
        await dl(mock, tmp_path, out.plan, journal=j, cancel=cancel, on_progress=lambda d, t: cancel.set() if d > 5 * 1024 * 1024 else None)
    part = next((tmp_path / "5" / "5").glob("*.part"))
    data = bytearray(part.read_bytes())
    data[1000] ^= 0xFF                                                                   # порча внутри проверенного префикса
    part.write_bytes(bytes(data))
    res = await dl(mock, tmp_path, DownloadPlan(**j.pending()[0].plan), journal=j)
    assert not res.resumed and res.sha256 == sha256_of(hlsgen.track_fid(ID, "video", 720), hlsgen.asset_size(400, 20000, INITB))


async def test_forbidden_master_is_forbidden_with_single_request(mock):
    await post(mock, "/_admin/config", {"hls_mode": "forbidden"})
    out = await preflight(mock)
    assert (out.result.status, out.result.reason_code) == ("forbidden", "stream_forbidden") and out.plan is None
    st = await stats(mock)
    assert st["by_kind"].get("hls", 0) == 1 and st["by_kind"].get("asset", 0) == 0       # ни повторов, ни обходов


@pytest.mark.parametrize("mode,reason,status", [("encrypted", "protected_stream", "skipped"), ("live", "live_stream", "skipped"),
                                                 ("missing", "stream_missing", "skipped")])
async def test_unsuitable_streams_are_skipped_without_downloading(mock, mode, reason, status):
    await post(mock, "/_admin/config", {"hls_mode": mode})
    out = await preflight(mock)
    assert (out.result.status, out.result.reason_code) == (status, reason) and out.plan is None
    assert (await stats(mock))["by_kind"].get("asset", 0) == 0                           # шифрованное не скачиваем и не трогаем


async def test_forbidden_segments_stop_without_retries(mock, tmp_path):
    out = await preflight(mock)
    await post(mock, "/_admin/config", {"hls_mode": "asset_forbidden"})
    with pytest.raises(DownloadError) as e:
        await dl(mock, tmp_path, out.plan)
    assert e.value.code == "stream_forbidden"
    assert (await stats(mock))["by_status"].get("403", 0) == 1                           # ровно один запрос


async def test_separate_segment_files_mode(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    await post(mock, "/_admin/config", {"hls_mode": "separate"})
    out = await preflight(mock)
    assert out.result.status == "download_queued"
    res = await dl(mock, tmp_path, out.plan)
    sizes = hlsgen.seg_sizes(SEG, SEGB, INITB)
    fid = hlsgen.track_fid(ID, "video", 720)
    exp = hashlib.sha256()
    for idx, sz in enumerate(sizes):
        for part in read_range(fid * 1000 + idx, 0, sz - 1):
            exp.update(part)
    assert res.sha256 == exp.hexdigest()


async def test_download_host_outside_whitelist_is_blocked(mock):
    out = await preflight(mock, download_hosts=["example.org"])
    assert (out.result.status, out.result.reason_code) == ("skipped", "download_host_blocked")
    assert (await stats(mock))["by_kind"].get("hls", 0) == 0


async def test_disk_low_before_any_segment(mock, tmp_path):
    out = await preflight(mock)
    with pytest.raises(DiskLow):
        await dl(mock, tmp_path, out.plan, min_free_gb=10 ** 9)
    assert (await stats(mock))["by_kind"].get("asset", 0) == 0 and not list(tmp_path.rglob("*.part"))


async def test_transient_error_in_segment_is_retried(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    out = await preflight(mock)
    await post(mock, "/_admin/config", {"drop_after": 5000, "drop_once": True})          # первый запрос к каждому файлу рвётся
    res = await dl(mock, tmp_path, out.plan)
    assert res.sha256 == expected_track_sha("video")


async def test_already_downloaded_is_idempotent(mock, tmp_path, monkeypatch):
    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    out = await preflight(mock)
    r1 = await dl(mock, tmp_path, out.plan)
    n = (await stats(mock))["by_kind"].get("asset", 0)
    r2 = await dl(mock, tmp_path, out.plan)
    assert r2.already_present and r2.sha256 == r1.sha256
    assert (await stats(mock))["by_kind"].get("asset", 0) == n


async def test_rehash_of_existing_file_does_not_block_event_loop(mock, tmp_path, monkeypatch):
    """Регрессия: повторная обработка уже скачанного файла в гигабайты хэшировалась в цикле событий, и heartbeat молчал минутами."""
    import time

    from lc_agent import hlsdl

    monkeypatch.setattr(hls, "ffmpeg_path", lambda: None)
    out = await preflight(mock)
    await dl(mock, tmp_path, out.plan)
    real = hlsdl._sha_of
    monkeypatch.setattr(hlsdl, "_sha_of", lambda *a, **k: (time.sleep(0.6), real(*a, **k))[1])      # «большой» файл: хэш идёт 0.6 с
    gaps, stop = [], False

    async def ticker():
        last = time.monotonic()
        while not stop:
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    r2 = await dl(mock, tmp_path, out.plan)
    stop = True
    await task
    assert r2.already_present and max(gaps) < 0.4
