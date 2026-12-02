"""Аутентификация, роли, сессии, CSRF, токены агентов (раздел 14)."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets as pysecrets
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from enum import IntEnum

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import Depends, Header, HTTPException, Request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common import signing
from lc_coordinator import models as m
from lc_coordinator.db import get_session
from lc_coordinator.services.audit import emit_event

SESSION_COOKIE = "lc_session"
CSRF_HEADER = "X-CSRF-Token"
AGENT_API_MAJOR = 1
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class Role(IntEnum):
    viewer = 1
    operator = 2
    administrator = 3


@dataclass
class Settings:
    session_secret: str
    secure_cookies: bool = True
    session_ttl_s: int = 8 * 3600
    login_max_attempts: int = 5
    login_window_s: int = 60
    ssh_max_session_s: float = 900.0         # короткоживущие SSH-сессии: 15 минут
    ssh_idle_s: float = 300.0                # автозавершение неактивной сессии: 5 минут
    ssh_known_hosts: str | None = None       # файл known_hosts: проверка ключей серверов обязательна
    ssh_insecure_hostkeys: bool = False      # только стенд/тесты
    require_wss: bool = True
    balancer_cpu_limit: float = 90.0         # выше — выдача блоков серверу приостанавливается
    balancer_ram_limit: float = 90.0
    balancer_disk_io_limit_mbs: float | None = None   # МБ/с (чтение+запись): выше — выдача блоков приостанавливается (6.3)
    balancer_net_limit_mbps: float | None = None      # Мбит/с (вход+выход): выше — выдача блоков приостанавливается (6.3)
    public_url: str | None = None            # адрес координатора для агентов
    signing_master: bytes = b""              # мастер-секрет ключей подписи агентов (пусто — выводится из session_secret)
    signing_mode: str = "optional"           # optional | required: подпись служебных сообщений агента (раздел 24)
    node_id: str = ""                        # имя экземпляра координатора (режим высокой доступности)
    node_url: str | None = None
    trace_sample: float = 1.0                # доля блоков с трассировкой
    otlp_endpoint: str | None = None         # OTLP/HTTP (JSON), например http://collector:4318/v1/traces
    agent_ca_file: str | None = None         # CA-сертификат, который кладётся на сервер при установке агента по SSH
    ssh_known_hosts_extra: str | None = None # записываемый known_hosts: серверы, добавленные на сайте по логину и паролю
    coordinator_ts_ip: str | None = None     # адрес координатора в Tailscale (100.x): серверу из другой сети прописывается он
    tailscale_authkey: str | None = None     # необязательный ключ Tailscale по умолчанию (чтобы не вводить каждый раз в форме)

    @classmethod
    def from_env(cls) -> "Settings":
        secret = os.environ.get("LC_SESSION_SECRET")
        if not secret:
            path = os.environ.get("LC_SESSION_SECRET_FILE")
            if path and os.path.exists(path):
                secret = open(path, encoding="utf-8").read().strip()
        if not secret:
            # эфемерный секрет: сессии не переживают рестарт, но дыры нет
            secret = pysecrets.token_urlsafe(48)
        master = os.environ.get("LC_SIGNING_KEY")
        mpath = os.environ.get("LC_SIGNING_KEY_FILE")
        if not master and mpath and os.path.exists(mpath):
            master = open(mpath, encoding="utf-8").read().strip()
        mode = os.environ.get("LC_AGENT_SIGNING", "required")
        if mode not in ("optional", "required"):
            raise ValueError("LC_AGENT_SIGNING должен быть optional или required")
        ts_key = os.environ.get("LC_TAILSCALE_AUTHKEY")
        ts_path = os.environ.get("LC_TAILSCALE_AUTHKEY_FILE")
        if not ts_key and ts_path and os.path.exists(ts_path):
            ts_key = open(ts_path, encoding="utf-8").read().strip()
        return cls(
            signing_master=(master or "").encode(), signing_mode=mode,
            node_id=os.environ.get("LC_NODE_ID") or f"{os.uname().nodename if hasattr(os, 'uname') else os.environ.get('COMPUTERNAME', 'node')}-{os.getpid()}",
            node_url=os.environ.get("LC_NODE_URL"), trace_sample=float(os.environ.get("LC_TRACE_SAMPLE", 1.0)),
            otlp_endpoint=os.environ.get("LC_OTLP_ENDPOINT"), agent_ca_file=os.environ.get("LC_AGENT_CA_FILE"),
            session_secret=secret, secure_cookies=os.environ.get("LC_INSECURE_COOKIES") != "1",
            ssh_max_session_s=float(os.environ.get("LC_SSH_MAX_SESSION_S", 900)),
            ssh_idle_s=float(os.environ.get("LC_SSH_IDLE_S", 300)),
            ssh_known_hosts=os.environ.get("LC_SSH_KNOWN_HOSTS"),
            ssh_known_hosts_extra=os.environ.get("LC_SSH_KNOWN_HOSTS_EXTRA") or None,
            coordinator_ts_ip=os.environ.get("LC_COORDINATOR_TS_IP") or None,
            tailscale_authkey=(ts_key or "").strip() or None,
            ssh_insecure_hostkeys=os.environ.get("LC_SSH_INSECURE") == "1",
            require_wss=os.environ.get("LC_INSECURE_COOKIES") != "1",
            balancer_cpu_limit=float(os.environ.get("LC_BALANCER_CPU_LIMIT", 90)),
            balancer_ram_limit=float(os.environ.get("LC_BALANCER_RAM_LIMIT", 90)),
            balancer_disk_io_limit_mbs=float(os.environ["LC_BALANCER_DISK_IO_LIMIT_MBS"])
            if os.environ.get("LC_BALANCER_DISK_IO_LIMIT_MBS") else None,
            balancer_net_limit_mbps=float(os.environ["LC_BALANCER_NET_LIMIT_MBPS"])
            if os.environ.get("LC_BALANCER_NET_LIMIT_MBPS") else None,
            public_url=os.environ.get("LC_PUBLIC_URL"))


_ph = PasswordHasher()


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


def sha256_hex(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def new_token() -> str:
    return pysecrets.token_urlsafe(32)


# ---------------------------------------------------------------- users / roles

def ensure_roles(s: Session) -> dict[str, int]:
    have = {r.name: r.id for r in s.scalars(select(m.Role))}
    for r in Role:
        if r.name not in have:
            row = m.Role(name=r.name)
            s.add(row)
            s.flush()
            have[r.name] = row.id
    return have


def create_user(s: Session, username: str, password: str, role: Role) -> m.User:
    roles = ensure_roles(s)
    u = m.User(username=username, password_hash=hash_password(password))
    s.add(u)
    s.flush()
    s.add(m.UserRole(user_id=u.id, role_id=roles[role.name]))
    s.flush()
    return u


def user_role(s: Session, user_id: int) -> Role | None:
    names = s.scalars(
        select(m.Role.name).join(m.UserRole, m.UserRole.role_id == m.Role.id).where(m.UserRole.user_id == user_id)
    ).all()
    ranks = [Role[n] for n in names if n in Role.__members__]
    return max(ranks) if ranks else None


# ---------------------------------------------------------------- sessions

class SessionManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._ser = URLSafeTimedSerializer(settings.session_secret, salt="lc-session")

    def issue(self, user_id: int) -> tuple[str, str]:
        csrf = pysecrets.token_urlsafe(24)
        return self._ser.dumps({"uid": user_id, "csrf": csrf}), csrf

    def read(self, cookie: str | None) -> dict | None:
        if not cookie:
            return None
        try:
            return self._ser.loads(cookie, max_age=self.settings.session_ttl_s)
        except BadSignature:
            return None


class LoginLimiter:
    """Не более N неудачных попыток входа за окно с одного IP."""

    def __init__(self, max_attempts: int, window_s: int, clock=time.monotonic):
        self.max, self.window, self.clock = max_attempts, window_s, clock
        self._fails: dict[str, deque[float]] = defaultdict(deque)

    def _trim(self, key: str) -> deque[float]:
        q = self._fails[key]
        now = self.clock()
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        return len(self._trim(key)) >= self.max

    def fail(self, key: str) -> None:
        self._trim(key).append(self.clock())

    def reset(self, key: str) -> None:
        self._fails.pop(key, None)


@dataclass
class CurrentUser:
    id: int
    username: str
    role: Role


def _state(request: Request):
    return request.app.state


def current_user_optional(request: Request, s: Session = Depends(get_session)) -> CurrentUser | None:
    st = _state(request)
    data = st.sessions.read(request.cookies.get(SESSION_COOKIE))
    if not data:
        return None
    if request.method not in SAFE_METHODS:
        sent = request.headers.get(CSRF_HEADER, "")
        if not hmac.compare_digest(sent, data["csrf"]):
            raise HTTPException(403, "CSRF-токен отсутствует или неверен")
    u = s.get(m.User, data["uid"])
    if not u or not u.is_active:
        return None
    role = user_role(s, u.id)
    if role is None:
        return None
    return CurrentUser(u.id, u.username, role)


def require_role(min_role: Role):
    def dep(user: CurrentUser | None = Depends(current_user_optional)) -> CurrentUser:
        if user is None:
            raise HTTPException(401, "требуется вход")
        if user.role < min_role:
            raise HTTPException(403, f"недостаточно прав: нужна роль {min_role.name}")
        return user

    return dep


# ---------------------------------------------------------------- агенты

def check_agent_api(x_agent_api: str | None) -> None:
    if x_agent_api is None:
        return
    try:
        major = int(x_agent_api.split(".")[0])
    except ValueError:
        raise HTTPException(400, "некорректный X-Agent-Api") from None
    if major != AGENT_API_MAJOR:
        raise HTTPException(426, f"несовместимая версия API агента: {x_agent_api}")


def signing_master(settings: Settings) -> bytes:
    """Мастер-секрет подписи: отдельный секрет либо производный от секрета сессий."""
    if settings.signing_master:
        return settings.signing_master
    return hmac.new(settings.session_secret.encode(), b"lc-agent-signing-master", hashlib.sha256).digest()


def worker_signing_key(settings: Settings, w: m.Worker) -> bytes | None:
    """Ключ подписи сервера (None, пока у сервера нет токена). Меняется вместе с токеном агента."""
    if not w.token_hash:
        return None
    return signing.derive_key(signing_master(settings), str(w.id), w.token_hash)


async def read_body(request: Request) -> bytes:
    """Тело запроса читается асинхронно один раз (нужно для проверки подписи); FastAPI затем использует кэш."""
    return await request.body()


def current_worker(
    request: Request,
    body: bytes = Depends(read_body),
    authorization: str | None = Header(None),
    x_agent_api: str | None = Header(None),
    s: Session = Depends(get_session),
) -> m.Worker:
    check_agent_api(x_agent_api)
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "нужен токен агента")
    token_hash = sha256_hex(authorization[7:].strip())
    w = s.scalars(select(m.Worker).where(m.Worker.token_hash == token_hash)).first()
    if not w:
        raise HTTPException(401, "неверный токен агента")
    st = _state(request)
    request.state.worker_id = w.id
    settings: Settings = st.settings
    signed = signing.H_SIG in request.headers
    if signed or settings.signing_mode == "required":
        key = worker_signing_key(settings, w)
        qs = request.url.query
        path_qs = request.url.path + (f"?{qs}" if qs else "")
        try:
            nonce = signing.verify_request(key, request.method, path_qs, request.headers, body,
                                           nonces=st.nonces, scope=str(w.id))
        except signing.SignatureError as e:
            emit_event(s, level="ERROR", op="agent.signature_rejected", worker_id=w.id, error_code=f"signature_{e.code}",
                       result="rejected", message=f"{w.name}: подпись запроса отклонена ({e.code})")
            s.commit()
            raise HTTPException(401, f"подпись запроса отклонена: {e.code}") from None
        request.state.sign_key, request.state.sign_nonce = key, nonce
    return w


def require_worker(worker_id: uuid.UUID, w: m.Worker = Depends(current_worker)) -> m.Worker:
    """Агент может обращаться только к собственным ресурсам /api/workers/{worker_id}/…"""
    if w.id != worker_id:
        raise HTTPException(403, "токен не принадлежит этому агенту")
    return w


def issue_enrollment_token(s: Session, w: m.Worker) -> str:
    """Одноразовый токен регистрации (показывается один раз, хранится только хэш)."""
    t = new_token()
    w.enroll_token_hash = sha256_hex(t)
    s.flush()
    return t


rotate_enrollment_token = issue_enrollment_token


def register_agent(s: Session, w: m.Worker, enroll_token: str) -> str:
    """Меняет одноразовый enrollment-токен на токен агента."""
    if not w.enroll_token_hash or not hmac.compare_digest(w.enroll_token_hash, sha256_hex(enroll_token)):
        raise HTTPException(401, "неверный или уже использованный токен регистрации")
    w.enroll_token_hash = None
    return issue_agent_token(s, w)


def issue_agent_token(s: Session, w: m.Worker) -> str:
    t = new_token()
    w.token_hash = sha256_hex(t)
    s.flush()
    return t


rotate_agent_token = issue_agent_token
