"""Генерация HLS для mock: тот же формат, что у реального сервиса (мастер, видео и звук отдельными дорожками,
fMP4 с EXT-X-MAP и сегментами-байтовыми диапазонами одного файла на «CDN»), плюс режимы отказов."""
from __future__ import annotations

QUALITIES = {720: (1280, 524304), 480: (852, 327280), 360: (640, 222552)}
MODES = ("open", "separate", "encrypted", "live", "forbidden", "missing", "asset_forbidden")


def track_fid(i: int, track: str, q: int) -> int:
    """Идентификатор детерминированного содержимого дорожки (для files.read_range)."""
    return i * 1000 + (q if track == "video" else 1)


def seg_sizes(n: int, base: int, init: int) -> list[int]:
    return [init] + [base + k for k in range(n)]


def asset_size(n: int, base: int, init: int) -> int:
    return sum(seg_sizes(n, base, init))


def master(base: str, vid: str) -> str:
    lines = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS",
             '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio/mp4a",NAME="Unknown",DEFAULT=YES,LANGUAGE="und",'
             'URI="media.m3u8?quality=720&type=audio&lang=und"']
    for q, (w, bw) in QUALITIES.items():
        lines.append(f'#EXT-X-STREAM-INF:PROGRAM-ID=0,BANDWIDTH={bw},CODECS="avc1.4D401F",RESOLUTION={w}x{q},'
                     'AUDIO="audio/mp4a",FRAME-RATE=25.000')
        lines.append(f"media.m3u8?quality={q}&type=video")
    return "\n".join(lines) + "\n"


def media(base: str, i: int, track: str, q: int, mode: str, n: int, seg_bytes: int, init: int) -> str:
    sizes = seg_sizes(n, seg_bytes, init)
    live = mode == "live"
    out = ["#EXTM3U", "#EXT-X-VERSION:6", "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-TARGETDURATION:5"]
    if not live:
        out.append("#EXT-X-PLAYLIST-TYPE:VOD")
    name = f"{track}_{q}"
    if mode == "separate":
        out.append(f'#EXT-X-MAP:URI="{base}/seg/{i}/{name}/init.mp4"')
    else:
        out.append(f'#EXT-X-MAP:URI="{base}/assets/{i}/{name}.mp4",BYTERANGE="{init}@0"')
    if mode == "encrypted":
        out.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{base}/key/{i}"')
    out.append("#EXT-X-MEDIA-SEQUENCE:0")
    off = init
    for k in range(n):
        out.append("#EXTINF:4,")
        if mode == "separate":
            out.append(f"{base}/seg/{i}/{name}/{k}.m4s")
        else:
            out.append(f"#EXT-X-BYTERANGE:{sizes[k + 1]}@{off}")
            out.append(f"{base}/assets/{i}/{name}.mp4?kcd=K{k}")
        off += sizes[k + 1]
    if not live:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"
