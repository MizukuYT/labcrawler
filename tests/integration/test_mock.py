import hashlib
import json
import re

import httpx
import pytest

from lc_mock.files import sha256_of
from lc_mock.scenarios import id_from_shortcode, shortcode


def get(url, **kw):
    return httpx.get(url, follow_redirects=False, timeout=10, **kw)


def player_options(text):
    m = re.search(r"var playerOptions = (\{.*?\});\s*\n", text, re.S)
    return json.loads(m.group(1))


def test_shortcode_roundtrip():
    for i in (0, 1, 10, 200673499, 2**63 - 1):
        assert id_from_shortcode(shortcode(i)) == i and len(shortcode(i)) == 22
    assert id_from_shortcode("x" * 22) is None


def test_found_flow_like_kinescope(mock):
    r = get(f"{mock}/10")
    assert r.status_code == 308 and r.headers["location"] == f"/{shortcode(10)}"
    page = get(f"{mock}{r.headers['location']}")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    po = player_options(page.text)
    assert po["playlist"][0]["title"] == "Mock video 10" and po["playlist"][0]["meta"]["type"] == "vod"
    assert "master.m3u8" in po["playlist"][0]["sources"]["hls"]["src"]
    ext = json.loads(re.search(r'id="mock-download">(.*?)</script>', page.text, re.S).group(1))
    assert ext["download_allowed"] is True and ext["download_url"].endswith("/files/10.mp4")


def test_default_statuses(mock):
    assert get(f"{mock}/1").status_code == 404 and get(f"{mock}/1").text == "404 page not found"
    assert get(f"{mock}/17").status_code == 403
    page = get(f"{mock}/{shortcode(5)}")
    ext = json.loads(re.search(r'id="mock-download">(.*?)</script>', page.text, re.S).group(1))
    assert ext["download_allowed"] is False and ext["download_url"] is None


def test_rules_override(mock):
    httpx.post(f"{mock}/_admin/rules", json=[
        {"match": {"ids": [1, 3]}, "action": "200", "params": {"title": "<b>Хитрое/../название</b>", "allowed": True}},
        {"match": {"ids": [4, 4]}, "action": "429", "params": {"retry_after": 7}},
        {"match": {"ids": [5, 5]}, "action": "500"},
        {"match": {"mod": [100, 7]}, "action": "403"},
    ])
    page = get(f"{mock}/{shortcode(2)}")
    assert page.status_code == 200 and "<b>" not in page.text.split("<title>")[1].split("</title>")[0]   # экранирование
    r = get(f"{mock}/4")
    assert r.status_code == 429 and r.headers["retry-after"] == "7"
    assert get(f"{mock}/5").status_code == 500
    assert get(f"{mock}/107").status_code == 403
    assert httpx.post(f"{mock}/_admin/rules", json={"match": {"all": True}, "action": "bogus"}).status_code == 422


def test_file_determinism_and_range(mock):
    httpx.post(f"{mock}/_admin/config", json={"file_size": 300_000})
    full = httpx.get(f"{mock}/files/10.mp4")
    assert full.status_code == 200 and len(full.content) == 300_000
    assert hashlib.sha256(full.content).hexdigest() == sha256_of(10, 300_000)
    assert full.headers["accept-ranges"] == "bytes" and full.headers["etag"]
    part = httpx.get(f"{mock}/files/10.mp4", headers={"Range": "bytes=100000-"})
    assert part.status_code == 206 and part.content == full.content[100000:]
    assert part.headers["content-range"] == "bytes 100000-299999/300000"
    tail = httpx.get(f"{mock}/files/10.mp4", headers={"Range": "bytes=-10"})
    assert tail.content == full.content[-10:]
    assert httpx.get(f"{mock}/files/10.mp4", headers={"Range": "bytes=999999-"}).status_code == 416
    head = httpx.head(f"{mock}/files/10.mp4")
    assert head.status_code == 200 and head.headers["content-length"] == "300000"
    # If-Range с чужим ETag => полный ответ
    assert httpx.get(f"{mock}/files/10.mp4", headers={"Range": "bytes=5-", "If-Range": '"other"'}).status_code == 200


def test_range_disabled(mock):
    httpx.post(f"{mock}/_admin/config", json={"range_enabled": False, "file_size": 1000})
    r = httpx.get(f"{mock}/files/10.mp4", headers={"Range": "bytes=10-"})
    assert r.status_code == 200 and len(r.content) == 1000 and "accept-ranges" not in r.headers


def test_file_drop_mid_body_once(mock):
    httpx.post(f"{mock}/_admin/config", json={"file_size": 500_000, "drop_after": 100_000})
    with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout)):
        httpx.get(f"{mock}/files/10.mp4")
    ok = httpx.get(f"{mock}/files/10.mp4")                      # drop_once: повтор проходит
    assert ok.status_code == 200 and len(ok.content) == 500_000


def test_page_drop(mock):
    httpx.post(f"{mock}/_admin/rules", json={"match": {"ids": [10, 10]}, "action": "drop"})
    with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
        get(f"{mock}/{shortcode(10)}")


def test_rate_limit_429_and_stats(mock):
    httpx.post(f"{mock}/_admin/rate_limit", json={"rps": 3, "retry_after": 2})
    # параллельно: скорость запросов не зависит от загрузки машины (последовательные могли укладываться в лимит)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(10) as ex:
        resp = list(ex.map(lambda _: get(f"{mock}/1"), range(10)))
    codes = [x.status_code for x in resp]
    assert 429 in codes and 404 in codes
    assert any(x.status_code == 429 and x.headers["retry-after"] == "2" for x in resp)
    st = httpx.get(f"{mock}/_admin/stats").json()
    assert st["by_status"]["429"] >= 2 and st["total"] >= 10
    httpx.post(f"{mock}/_admin/rate_limit", json={"rps": None})
    assert get(f"{mock}/1").status_code == 404


def test_delay_rule_and_latency(mock):
    import time
    httpx.post(f"{mock}/_admin/rules", json={"match": {"ids": [1, 1]}, "action": "delay", "params": {"seconds": 0.3}})
    t = time.monotonic()
    assert get(f"{mock}/1").status_code == 404
    assert time.monotonic() - t >= 0.3


def test_reset(mock):
    httpx.post(f"{mock}/_admin/rules", json={"match": {"all": True}, "action": "500"})
    assert get(f"{mock}/1").status_code == 500
    httpx.post(f"{mock}/_admin/reset")
    assert get(f"{mock}/1").status_code == 404
    assert httpx.get(f"{mock}/_admin/stats").json()["total"] == 1
