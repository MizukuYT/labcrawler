import random
from pathlib import Path

import httpx
import pytest

from lc_agent.checker import CheckCfg, check_id
from lc_agent.ratelimit import Limiters
from lc_mock.server import page_html

FIX = Path(__file__).parent.parent / "fixtures"
PAGE = (FIX / "kinescope_page.html").read_text(encoding="utf-8")


class Net:
    """Программируемый HTTP-слой: handler(request) -> Response; ведёт журнал запросов."""

    def __init__(self, handler):
        self.handler, self.log = handler, []

    def client(self):
        def h(req: httpx.Request):
            self.log.append((req.method, str(req.url)))
            return self.handler(req)
        return httpx.AsyncClient(transport=httpx.MockTransport(h))


def cfg(**kw):
    return CheckCfg(url_template="http://kinescope.io/{id}", allowed_hosts=["kinescope.io"], **{"retry_base": 0.01, "retry_max": 0.05, **kw})


def limiters():
    return Limiters.create(1000, 1000, 100)


async def nosleep(_):
    return None


def redirect(to, code=308):
    return httpx.Response(code, headers={"location": to})


def kine_handler(req: httpx.Request):
    p = req.url.path
    if req.url.scheme == "http":
        return redirect(str(req.url).replace("http://", "https://", 1), 301)
    if p == "/200673499":
        return redirect("/oke6NX4JAZZGMGaWqkRZYK")
    if p == "/oke6NX4JAZZGMGaWqkRZYK":
        return httpx.Response(200, text=PAGE, headers={"content-type": "text/html; charset=utf-8"})
    return httpx.Response(404, text="404 page not found")


async def run(handler, i=1, config=None, **kw):
    net = Net(handler)
    async with net.client() as c:
        out = await check_id(c, i, config or cfg(), limiters(), sleep=nosleep, rng=random.Random(1), **kw)
    return out, net


async def test_real_format_without_download_permission_is_skipped():
    out, net = await run(kine_handler, 200673499)
    r = out.result
    assert (r.status, r.reason_code) == ("skipped", "download_not_allowed")        # критерий 16
    assert r.title == "Пример материала № 200673499" and r.extra["video_uuid"] and r.extra["qualities"] == [360, 480, 720]
    assert r.source_url == "http://kinescope.io/200673499" and out.plan is None
    assert [m for m, _ in net.log] == ["GET", "GET", "GET"]        # http->https, ->shortcode, страница: ни одного лишнего


async def test_not_found():
    out, _ = await run(kine_handler, 1)
    assert out.result.status == "not_found" and out.result.http_status == 404


async def test_403_is_forbidden_with_single_request():
    out, net = await run(lambda r: httpx.Response(403, text="no"))
    assert out.result.status == "forbidden" and len(net.log) == 1 and out.retries == 0
    out, net = await run(lambda r: httpx.Response(401, text="no"))
    assert out.result.status == "forbidden" and len(net.log) == 1


async def test_429_retry_after_then_success():
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "1"})
        return httpx.Response(404, text="404 page not found")

    sleeps = []

    async def sl(d):
        sleeps.append(d)

    net = Net(h)
    async with net.client() as c:
        out = await check_id(c, 1, cfg(), limiters(), sleep=sl, rng=random.Random(1))
    assert out.result.status == "not_found" and out.retries == 1
    assert sleeps and sleeps[0] >= 1                       # Retry-After уважается


async def test_persistent_429_ends_as_rate_limited():
    out, net = await run(lambda r: httpx.Response(429), config=cfg(max_retries=2))
    assert out.result.status == "rate_limited" and out.result.reason_code == "retries_exhausted" and len(net.log) == 3


async def test_503_retries_then_failed():
    seen = []
    out, net = await run(lambda r: httpx.Response(503), config=cfg(max_retries=4), on_retry=lambda *a: seen.append(a))
    assert out.result.status == "failed" and out.result.reason_code == "retries_exhausted"
    assert len(net.log) == 5 and out.retries == 4 == len(seen)
    assert [s[2] for s in seen] == [1, 2, 3, 4]            # номера попыток


async def test_503_then_ok():
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        return httpx.Response(503) if state["n"] < 3 else httpx.Response(404, text="x")

    out, _ = await run(h)
    assert out.result.status == "not_found" and out.retries == 2


async def test_network_error_retried():
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ConnectError("boom")
        return httpx.Response(404, text="x")

    out, _ = await run(h)
    assert out.result.status == "not_found"


async def test_other_4xx_is_final_failed():
    out, net = await run(lambda r: httpx.Response(400))
    assert out.result.status == "failed" and out.result.reason_code == "http_400" and len(net.log) == 1


@pytest.mark.parametrize("target", ["http://169.254.169.254/latest/meta-data", "http://localhost:8080/x",
                                    "https://evil.example.com/x", "file:///etc/passwd", "ftp://kinescope.io/x"])
async def test_redirect_to_foreign_host_blocked(target):
    out, net = await run(lambda r: redirect(target))
    assert out.result.status == "failed" and out.result.reason_code == "redirect_blocked"
    assert len(net.log) == 1                              # второй запрос не выполнялся (Review Focus 2)


async def test_subdomain_redirect_allowed_but_lookalike_not():
    def h(req):
        if req.url.host == "kinescope.io":
            return redirect("https://cdn.kinescope.io/x")
        return httpx.Response(404, text="x")

    out, _ = await run(h)
    assert out.result.status == "not_found"
    out, _ = await run(lambda r: redirect("https://kinescope.io.evil.com/x"))
    assert out.result.reason_code == "redirect_blocked"


async def test_redirect_loop():
    out, net = await run(lambda r: redirect("/again"))
    assert out.result.reason_code == "too_many_redirects" and len(net.log) == 6


async def test_layout_change_is_parse_error_not_not_found():
    out, _ = await run(lambda r: httpx.Response(200, text="<html><body>новая вёрстка</body></html>"))
    assert out.result.status == "failed" and out.result.reason_code == "parse_error"      # Review Focus 3


async def test_huge_body_is_rejected():
    out, _ = await run(lambda r: httpx.Response(200, content=b"x" * (3 * 1024 * 1024)))
    assert out.result.reason_code == "parse_error"


def allowed_handler(head_headers=None, head_status=200, mime="video/mp4", allowed=True, size=1000):
    def h(req):
        if req.url.path == "/10":
            return httpx.Response(200, text=page_html(10, "http://kinescope.io", "t", allowed, mime, size))
        if req.url.path == "/files/10.mp4":
            hh = {"content-type": mime, "content-length": str(size), "accept-ranges": "bytes", "etag": '"e"'}
            hh.update(head_headers or {})
            return httpx.Response(head_status, headers=hh)
        return httpx.Response(404)
    return h


async def test_allowed_file_is_queued_with_plan():
    out, net = await run(allowed_handler(), 10)
    r = out.result
    assert r.status == "download_queued" and out.plan.url == "http://kinescope.io/files/10.mp4"
    assert out.plan.size == 1000 and out.plan.accept_ranges and out.plan.etag == '"e"' and r.mime == "video/mp4"
    assert [m for m, _ in net.log] == ["GET", "HEAD"]


@pytest.mark.parametrize(
    "kw,status,reason",
    [
        (dict(mime="text/html"), "skipped", "bad_mime"),
        (dict(head_headers={"content-length": "0"}, size=0), "skipped", "empty"),
        (dict(head_status=403), "forbidden", "file_http_403"),
        (dict(head_status=404), "failed", "preflight_http_404"),
        (dict(allowed=False), "skipped", "download_not_allowed"),
    ],
)
async def test_preflight_decisions(kw, status, reason):
    out, _ = await run(allowed_handler(**kw), 10)
    assert (out.result.status, out.result.reason_code) == (status, reason) and out.plan is None


async def test_download_url_on_foreign_host_is_not_requested():
    def h(req):
        page = page_html(10, "http://evil.example.com", "t", True, "video/mp4", 1)
        return httpx.Response(200, text=page)

    out, net = await run(h, 10)
    assert out.result.reason_code == "download_host_blocked" and len(net.log) == 1


# ---- предпроверка файла (HEAD): временные сбои повторяются, как и проверка страницы (раздел 9, 13)

def flaky_head(failures, error=None, status=503, retry_after=None):
    """Первые `failures` запросов HEAD завершаются сетевой ошибкой (error) или статусом, затем — норма."""
    state = {"n": 0}
    ok = allowed_handler()

    def h(req):
        if req.method == "HEAD":
            state["n"] += 1
            if state["n"] <= failures:
                if error:
                    raise error
                return httpx.Response(status, headers={"retry-after": str(retry_after)} if retry_after is not None else {})
        return ok(req)
    return h, state


async def test_head_network_error_is_retried_then_queued():
    h, state = flaky_head(2, error=httpx.ReadTimeout("slow"))
    out, net = await run(h, 10)
    assert out.result.status == "download_queued" and state["n"] == 3 and out.retries == 2


async def test_head_503_is_retried_then_queued():
    h, state = flaky_head(1, status=503)
    out, _ = await run(h, 10)
    assert out.result.status == "download_queued" and state["n"] == 2


async def test_head_429_waits_for_retry_after_then_queued():
    h, state = flaky_head(1, status=429, retry_after=3)
    slept = []

    async def sleep(d):
        slept.append(d)

    net = Net(h)
    async with net.client() as c:
        out = await check_id(c, 10, cfg(), limiters(), sleep=sleep, rng=random.Random(1))
    assert out.result.status == "download_queued" and slept and slept[0] >= 3


async def test_head_persistent_network_error_ends_failed_after_the_retry_limit():
    h, state = flaky_head(99, error=httpx.ConnectError("down"))
    out, _ = await run(h, 10, config=cfg(max_retries=3))
    assert out.result.status == "failed" and out.result.reason_code == "preflight_network_error"
    assert state["n"] == 4 and out.retries == 3                      # первая попытка + 3 повтора


async def test_head_403_is_not_retried():
    h, state = flaky_head(99, status=403)
    out, _ = await run(h, 10)
    assert out.result.status == "forbidden" and state["n"] == 1      # доступ запрещён: один запрос, без повторов и обходов
