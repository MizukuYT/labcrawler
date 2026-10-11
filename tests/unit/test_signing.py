"""Подписанные служебные сообщения (раздел 24, п. 13)."""
import pytest

from lc_common import signing as sg

KEY = sg.derive_key(b"master-secret", "worker-1", "tokenhash")


def hdr(body=b'{"a":1}', **kw):
    return sg.sign_request(KEY, "POST", "/api/workers/w/progress", body, **kw)


def test_derive_key_depends_on_every_input():
    base = sg.derive_key(b"m", "w", "t")
    assert base == sg.derive_key(b"m", "w", "t")
    assert len({base, sg.derive_key(b"m2", "w", "t"), sg.derive_key(b"m", "w2", "t"), sg.derive_key(b"m", "w", "t2")}) == 4


def test_valid_request_verifies():
    h = hdr(now=1000)
    nonce = sg.verify_request(KEY, "POST", "/api/workers/w/progress", h, b'{"a":1}', now=1000)
    assert nonce == h[sg.H_NONCE]


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/workers/w/progress", b'{"a":1}'),          # другой метод
    ("POST", "/api/workers/w/lease", b'{"a":1}'),            # другой путь
    ("POST", "/api/workers/w/progress", b'{"a":2}'),         # изменено тело
    ("POST", "/api/workers/w/progress?x=1", b'{"a":1}'),     # добавлен параметр
])
def test_any_tampering_is_rejected(method, path, body):
    h = hdr(now=1000)
    with pytest.raises(sg.SignatureError) as e:
        sg.verify_request(KEY, method, path, h, body, now=1000)
    assert e.value.code == "bad_signature"


def test_wrong_key_and_missing_headers():
    h = hdr(now=1000)
    other = sg.derive_key(b"other", "worker-1", "tokenhash")
    with pytest.raises(sg.SignatureError):
        sg.verify_request(other, "POST", "/api/workers/w/progress", h, b'{"a":1}', now=1000)
    with pytest.raises(sg.SignatureError) as e:
        sg.verify_request(KEY, "POST", "/p", {}, b"", now=1000)
    assert e.value.code == "missing"


def test_stale_and_future_timestamps_rejected():
    h = hdr(now=1000)
    for now in (1000 + sg.MAX_SKEW_S + 1, 1000 - sg.MAX_SKEW_S - 1):
        with pytest.raises(sg.SignatureError) as e:
            sg.verify_request(KEY, "POST", "/api/workers/w/progress", h, b'{"a":1}', now=now)
        assert e.value.code == "stale"
    sg.verify_request(KEY, "POST", "/api/workers/w/progress", h, b'{"a":1}', now=1000 + sg.MAX_SKEW_S)   # граница допустима


def test_replay_is_rejected_but_other_scope_is_independent():
    cache = sg.NonceCache()
    h = hdr(now=1000)
    args = (KEY, "POST", "/api/workers/w/progress", h, b'{"a":1}')
    sg.verify_request(*args, now=1000, nonces=cache, scope="w1")
    with pytest.raises(sg.SignatureError) as e:
        sg.verify_request(*args, now=1001, nonces=cache, scope="w1")
    assert e.value.code == "replay"
    sg.verify_request(*args, now=1001, nonces=cache, scope="w2")


def test_nonce_cache_expires_and_is_bounded():
    c = sg.NonceCache(ttl_s=10, max_size=3)
    assert c.check_and_add("s", "a", now=0)
    assert not c.check_and_add("s", "a", now=5)
    assert c.check_and_add("s", "a", now=100)                     # окно истекло: nonce забыт
    for i in range(10):
        c.check_and_add("s", f"n{i}", now=100)
    assert len(c._seen) <= 4


def test_response_is_bound_to_request_nonce_and_body():
    h = sg.sign_response(KEY, 200, "nonce-1", b'{"commands":[]}', now=1000)
    sg.verify_response(KEY, 200, h, "nonce-1", b'{"commands":[]}', now=1000)
    for status, nonce, body in ((200, "nonce-2", b'{"commands":[]}'),            # ответ на другой запрос
                                (200, "nonce-1", b'{"commands":["cancel"]}'),     # подменены команды
                                (500, "nonce-1", b'{"commands":[]}')):            # подменён код
        with pytest.raises(sg.SignatureError):
            sg.verify_response(KEY, status, h, nonce, body, now=1000)
    with pytest.raises(sg.SignatureError) as e:
        sg.verify_response(KEY, 200, {}, "nonce-1", b"", now=1000)
    assert e.value.code == "missing"


def test_blob_signature():
    s = sg.sign_blob(KEY, "build1", "sha", 123)
    assert sg.verify_blob(KEY, s, "build1", "sha", 123)
    assert not sg.verify_blob(KEY, s, "build1", "sha", 124)
    assert not sg.verify_blob(KEY, "", "build1", "sha", 123)
