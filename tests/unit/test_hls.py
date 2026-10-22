import pytest

from lc_agent import hls
from lc_agent.hls import HlsError, parse_master, parse_media, pick_audio, pick_variant, plan_stream

BASE = "https://video.example/abc/master.m3u8"
CDN = "https://cdn.example/assets"

MASTER = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-INDEPENDENT-SEGMENTS
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio/mp4a",NAME="Unknown",DEFAULT=YES,LANGUAGE="und",URI="media.m3u8?quality=720&type=audio&lang=und"
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=524304,CODECS="avc1.4D401F",RESOLUTION=1280x720,AUDIO="audio/mp4a",FRAME-RATE=25.000
media.m3u8?quality=720&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=222552,CODECS="avc1.4D401E",RESOLUTION=640x360,AUDIO="audio/mp4a",FRAME-RATE=25.000
media.m3u8?quality=360&type=video
#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH=327280,CODECS="avc1.4D401F",RESOLUTION=852x480,AUDIO="audio/mp4a",FRAME-RATE=25.000
media.m3u8?quality=480&type=video
"""


def media(name, n=3, key="", endlist=True, vod=True, same_url=False):
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-TARGETDURATION:5"]
    if vod:
        lines.append("#EXT-X-PLAYLIST-TYPE:VOD")
    lines.append(f'#EXT-X-MAP:URI="{CDN}/{name}.mp4",BYTERANGE="800@0"')
    if key:
        lines.append(key)
    off = 800
    for i in range(n):
        lines += ["#EXTINF:4,", f"#EXT-X-BYTERANGE:{1000 + i}@{off}", f"{CDN}/{name}.mp4" + ("" if same_url else f"?kcd=K{i}")]
        off += 1000 + i
    if endlist:
        lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def test_master_variants_and_audio():
    m = parse_master(MASTER, BASE)
    assert [v.height for v in m.variants] == [720, 360, 480]
    assert m.variants[0].uri == "https://video.example/abc/media.m3u8?quality=720&type=video"      # относительные ссылки
    assert m.audio[0].default and m.audio[0].uri.endswith("type=audio&lang=und") and not m.protected
    assert pick_variant(m).height == 720
    assert pick_variant(m, max_height=480).height == 480
    assert pick_variant(m, max_height=100).height == 720                    # нечего выбрать — берём лучшее из имеющихся
    assert pick_audio(m, m.variants[0]).name == "Unknown"


def test_media_byteranges_and_init():
    pl = parse_media(media("video", 3), "https://video.example/x/media.m3u8")
    assert pl.endlist and pl.vod and not pl.protected
    assert (pl.init.start, pl.init.length) == (0, 800)
    assert [(s.start, s.length) for s in pl.segments] == [(800, 1000), (1800, 1001), (2801, 1002)]
    assert pl.total_duration == 12


def test_byterange_without_offset_continues_previous_range():
    text = ("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n#EXT-X-BYTERANGE:100@50\nfile.mp4\n"
            "#EXTINF:4,\n#EXT-X-BYTERANGE:70\nfile.mp4\n#EXT-X-ENDLIST\n")
    pl = parse_media(text, "https://h/p.m3u8")
    assert [(s.start, s.length) for s in pl.segments] == [(50, 100), (150, 70)]


def test_chunks_merge_only_identical_urls():
    pl = parse_media(media("v", 4, same_url=False), "https://h/p.m3u8")
    chunks, total = hls.chunks_of(pl)
    assert len(chunks) == 5 and total == 800 + 1000 + 1001 + 1002 + 1003            # разные kcd — не сливаем
    pl = parse_media(media("v", 4, same_url=True), "https://h/p.m3u8")
    chunks, total = hls.chunks_of(pl)
    assert chunks == [[f"{CDN}/v.mp4", 0, 800 + 4006 - 1]] and total == 4806        # один URL — один диапазон


def test_merge_respects_limit():
    pl = parse_media(media("v", 10, same_url=True), "https://h/p.m3u8")
    chunks, _ = hls.chunks_of(pl, max_merge=3000)
    assert len(chunks) > 1 and all(c[2] - c[1] + 1 <= 3000 for c in chunks)
    assert chunks[0][1] == 0 and chunks[-1][2] == 800 + sum(1000 + i for i in range(10)) - 1
    for a, b in zip(chunks, chunks[1:]):
        assert b[1] == a[2] + 1                                                       # без пропусков


@pytest.mark.parametrize("key", ['#EXT-X-KEY:METHOD=AES-128,URI="k.key"', '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"'])
def test_encryption_marks_playlist_protected(key):
    assert parse_media(media("v", 2, key=key), "https://h/p.m3u8").protected
    assert not parse_media(media("v", 2, key="#EXT-X-KEY:METHOD=NONE"), "https://h/p.m3u8").protected


def test_session_key_in_master_is_protected():
    assert parse_master(MASTER + '#EXT-X-SESSION-KEY:METHOD=AES-128,URI="k"\n', BASE).protected


@pytest.mark.parametrize("bad", ["", "<html></html>", "#EXTM3U\n#EXT-X-VERSION:3\n"])
def test_garbage_is_parse_error(bad):
    with pytest.raises(HlsError):
        parse_media(bad, "https://h/p.m3u8")


def fetcher(pages: dict, status_for: dict | None = None):
    async def fetch(url):
        if status_for and url in status_for:
            return status_for[url], ""
        if url in pages:
            return 200, pages[url]
        return 404, ""
    return fetch


PAGES = {
    BASE: MASTER,
    "https://video.example/abc/media.m3u8?quality=720&type=video": media("video720", 5),
    "https://video.example/abc/media.m3u8?quality=480&type=video": media("video480", 5),
    "https://video.example/abc/media.m3u8?quality=720&type=audio&lang=und": media("audio", 5),
}


async def test_plan_stream_video_and_audio_tracks():
    plan = await plan_stream(fetcher(PAGES), BASE)
    assert [t.name for t in plan.tracks] == ["video", "audio"] and plan.height == 720
    assert plan.est_size == sum(t.total for t in plan.tracks) > 0 and plan.duration == 20
    assert len(plan.fingerprint) == 64
    lo = await plan_stream(fetcher(PAGES), BASE, max_height=480)
    assert lo.height == 480 and lo.fingerprint != plan.fingerprint


@pytest.mark.parametrize(
    "status,code",
    [(401, "stream_forbidden"), (403, "stream_forbidden"), (407, "stream_forbidden"), (451, "stream_forbidden"),
     (404, "stream_missing"), (429, "rate_limited"), (503, "retryable"), (418, "hls_http_error")],
)
async def test_master_status_codes_never_bypass(status, code):
    with pytest.raises(HlsError) as e:
        await plan_stream(fetcher({}, {BASE: status}), BASE)
    assert e.value.code == code


async def test_forbidden_media_playlist_is_forbidden():
    with pytest.raises(HlsError) as e:
        await plan_stream(fetcher(PAGES, {"https://video.example/abc/media.m3u8?quality=720&type=audio&lang=und": 403}), BASE)
    assert e.value.code == "stream_forbidden"


async def test_protected_and_live_are_skipped_not_downloaded():
    enc = dict(PAGES)
    enc["https://video.example/abc/media.m3u8?quality=720&type=video"] = media("v", 3, key='#EXT-X-KEY:METHOD=AES-128,URI="k"')
    with pytest.raises(HlsError) as e:
        await plan_stream(fetcher(enc), BASE)
    assert e.value.code == "protected_stream"
    live = dict(PAGES)
    live["https://video.example/abc/media.m3u8?quality=720&type=video"] = media("v", 3, endlist=False, vod=False)
    with pytest.raises(HlsError) as e:
        await plan_stream(fetcher(live), BASE)
    assert e.value.code == "live_stream"


async def test_only_text_playlists_are_fetched():
    seen = []

    async def fetch(url):
        seen.append(url)
        return 200, PAGES[url]

    await plan_stream(fetch, BASE)
    assert all(u.startswith("https://video.example/abc/") and "m3u8" in u for u in seen)    # ни одного сегмента на этапе плана
    assert len(seen) == 3


def test_track_kind():
    pl = parse_media(media("v", 2), "https://h/p.m3u8")
    assert hls.track_kind(pl) == "fmp4"
    ts = parse_media("#EXTM3U\n#EXTINF:4,\nseg0.ts\n#EXTINF:4,\nseg1.ts\n#EXT-X-ENDLIST\n", "https://h/p.m3u8")
    assert hls.track_kind(ts) == "ts"


async def test_empty_master_playlist_is_skipped_as_unavailable_stream_not_a_parse_error():
    """Регрессия с настоящего kinescope.io: эфир без записи отдаёт мастер-плейлист из двух строк; это пропуск, а не окончательная ошибка."""
    empty = {BASE: "#EXTM3U\n#EXT-X-VERSION:3\n"}
    with pytest.raises(HlsError) as e:
        await plan_stream(fetcher(empty), BASE)
    assert e.value.code == "live_stream"
