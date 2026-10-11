"""Подписанные служебные сообщения координатор <-> агент (раздел 24: HMAC-SHA256).

Запрос агента подписывается ключом сервера:
    X-LC-Timestamp: unix-время (секунды)
    X-LC-Nonce:     случайная строка, одноразовая в пределах окна времени
    X-LC-Signature: HMAC-SHA256(ключ, "v1\\nREQ\\n<METHOD>\\n<путь?запрос>\\n<ts>\\n<nonce>\\n<sha256(тело)>")
Ответ координатора подписывается тем же ключом и привязан к nonce запроса:
    X-LC-Signature: HMAC-SHA256(ключ, "v1\\nRESP\\n<код>\\n<ts>\\n<nonce запроса>\\n<sha256(тело)>")
Так подмена команд (`cancel`, `update`, `drop_chunk`) и желаемой конфигурации по пути невозможна, а чужой ответ
нельзя подставить в другой запрос. Ключ сервера выводится из мастер-секрета координатора и хэша токена агента,
поэтому в БД не хранится и меняется при ротации токена.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets as pysecrets
import time
from collections import OrderedDict

VERSION = "v1"
H_TS, H_NONCE, H_SIG = "X-LC-Timestamp", "X-LC-Nonce", "X-LC-Signature"
MAX_SKEW_S = 300


class SignatureError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


def derive_key(master: bytes, worker_id: str, token_hash: str) -> bytes:
    """Ключ подписи сервера: HMAC(мастер, "agent-signing-v1|id|хэш токена")."""
    return hmac.new(master, f"agent-signing-v1|{worker_id}|{token_hash}".encode(), hashlib.sha256).digest()


def body_digest(body: bytes | None) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def _mac(key: bytes, message: str) -> str:
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def request_message(method: str, path_qs: str, ts: str, nonce: str, body: bytes | None) -> str:
    return "\n".join((VERSION, "REQ", method.upper(), path_qs, ts, nonce, body_digest(body)))


def response_message(status: int, ts: str, req_nonce: str, body: bytes | None) -> str:
    return "\n".join((VERSION, "RESP", str(status), ts, req_nonce, body_digest(body)))


def sign_request(key: bytes, method: str, path_qs: str, body: bytes | None, *, now: float | None = None,
                 nonce: str | None = None) -> dict[str, str]:
    ts = str(int(now if now is not None else time.time()))
    nonce = nonce or pysecrets.token_hex(12)
    return {H_TS: ts, H_NONCE: nonce, H_SIG: _mac(key, request_message(method, path_qs, ts, nonce, body))}


class NonceCache:
    """Запомненные nonce в пределах окна времени (защита от повторного воспроизведения запроса)."""

    def __init__(self, ttl_s: float = 2 * MAX_SKEW_S, max_size: int = 200_000):
        self.ttl, self.max = ttl_s, max_size
        self._seen: OrderedDict[tuple[str, str], float] = OrderedDict()

    def check_and_add(self, scope: str, nonce: str, now: float | None = None) -> bool:
        """True — nonce новый; False — повтор."""
        now = now if now is not None else time.time()
        while self._seen:
            k, t = next(iter(self._seen.items()))
            if now - t > self.ttl or len(self._seen) > self.max:
                self._seen.popitem(last=False)
            else:
                break
        key = (scope, nonce)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True


def verify_request(key: bytes, method: str, path_qs: str, headers, body: bytes | None, *, now: float | None = None,
                   nonces: NonceCache | None = None, scope: str = "") -> str:
    """Проверяет подпись запроса; возвращает nonce. Бросает SignatureError(код)."""
    ts, nonce, sig = headers.get(H_TS), headers.get(H_NONCE), headers.get(H_SIG)
    if not (ts and nonce and sig):
        raise SignatureError("missing", "нет заголовков подписи")
    try:
        t = int(ts)
    except ValueError:
        raise SignatureError("bad_timestamp", "некорректное время") from None
    now = now if now is not None else time.time()
    if abs(now - t) > MAX_SKEW_S:
        raise SignatureError("stale", "время запроса вне допустимого окна")
    expected = _mac(key, request_message(method, path_qs, ts, nonce, body))
    if not hmac.compare_digest(expected, sig):
        raise SignatureError("bad_signature", "подпись не совпадает")
    if nonces is not None and not nonces.check_and_add(scope, nonce, now):
        raise SignatureError("replay", "повтор запроса")
    return nonce


def sign_response(key: bytes, status: int, req_nonce: str, body: bytes | None, *, now: float | None = None) -> dict[str, str]:
    ts = str(int(now if now is not None else time.time()))
    return {H_TS: ts, H_SIG: _mac(key, response_message(status, ts, req_nonce, body))}


def verify_response(key: bytes, status: int, headers, req_nonce: str, body: bytes | None, *,
                    now: float | None = None) -> None:
    ts, sig = headers.get(H_TS), headers.get(H_SIG)
    if not (ts and sig):
        raise SignatureError("missing", "ответ не подписан")
    try:
        t = int(ts)
    except ValueError:
        raise SignatureError("bad_timestamp", "некорректное время ответа") from None
    now = now if now is not None else time.time()
    if abs(now - t) > MAX_SKEW_S:
        raise SignatureError("stale", "время ответа вне допустимого окна")
    expected = _mac(key, response_message(status, ts, req_nonce, body))
    if not hmac.compare_digest(expected, sig):
        raise SignatureError("bad_signature", "подпись ответа не совпадает")


def sign_blob(key: bytes, *parts: object) -> str:
    """Подпись произвольного набора полей (например, описание пакета обновления в desired)."""
    return _mac(key, "\n".join((VERSION, "BLOB", *map(str, parts))))


def verify_blob(key: bytes, signature: str, *parts: object) -> bool:
    return hmac.compare_digest(sign_blob(key, *parts), signature or "")
