"""Консоль SSH в браузере без JavaScript (раздел 11.4).

Подключение выполняется только по кнопке «Подключиться»: страницы сайта сами к серверам не ходят. Сеанс не хранится в памяти
координатора (их два, за балансировщиком): его состояние — рабочий каталог, время начала и последней команды, прокрутка
вывода — лежит в скрытом поле формы и подписано ключом сессии. Подделать срок, чужой сервер или чужого пользователя нельзя;
каждая команда по-прежнему проходит политику, аудит и ограничения времени/объёма.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import shlex
import time
import zlib

MARK = "__LC_PWD__"
MAX_CWD = 512
MAX_ENTRIES = 40                 # сколько последних команд помнит экран
MAX_HIST_CHARS = 30000           # и сколько символов вывода (старое отбрасывается)
MAX_STATE = 200_000

# что выполняется сразу после подключения: кто, где, какая система (одной командой, не зависит от оболочки)
PROBE = "printf '%s@%s\\n' \"$(id -un)\" \"$(hostname)\"; pwd; uname -sr"

QUICK = ("df -h", "free -h", "uptime", "ls -la", "ps aux --sort=-%cpu | head -15")

_CWD_OK = re.compile(r"/[^\x00-\x1f\x7f]*")


def clean_cwd(value: str | None, default: str = "/") -> str:
    """Рабочий каталог из состояния/вывода сервера: только абсолютный путь без управляющих символов."""
    v = (value or "").strip()
    return v if v and len(v) <= MAX_CWD and _CWD_OK.fullmatch(v) else default


def pack(secret: str, data: dict) -> str:
    raw = zlib.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(), 6)
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{body}.{_sig(secret, body)}"


def unpack(secret: str, token: str | None) -> dict | None:
    """Состояние сеанса или None, если подпись неверна / поле повреждено / слишком большое."""
    if not token or len(token) > MAX_STATE or "." not in token:
        return None
    body, _, sig = token.rpartition(".")
    if not hmac.compare_digest(sig, _sig(secret, body)):
        return None
    try:
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)), 0, MAX_STATE * 8).decode())
    except (ValueError, zlib.error, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _sig(secret: str, body: str) -> str:
    return hmac.new(b"ssh-console:" + secret.encode(), body.encode(), hashlib.sha256).hexdigest()[:32]


def wrap_command(cwd: str, line: str) -> str:
    """Команда пользователя, выполняемая в сохранённом каталоге; после неё печатается новый каталог и код выхода."""
    return (f"cd -- {shlex.quote(cwd)} 2>/dev/null || cd ~\n{line}\n__lc_rc=$?\n"
            f"printf '\\n{MARK}%s\\n%s\\n' \"$PWD\" \"$__lc_rc\"\n")


def parse_output(text: str) -> tuple[str, str | None, int | None]:
    """(вывод без служебных строк, новый каталог, код выхода). Нет метки — оболочка завершилась раньше (например, exit)."""
    head, sep, tail = text.rpartition("\n" + MARK)
    if not sep:
        return text, None, None
    lines = tail.split("\n")
    cwd = clean_cwd(lines[0], "") or None
    try:
        rc = int(lines[1])
    except (IndexError, ValueError):
        rc = None
    return head, cwd, rc


def probe_info(stdout: str, user: str, host: str) -> tuple[str, str, str]:
    """(user@host, каталог, система) из ответа PROBE; при любых странностях — разумные значения по умолчанию."""
    lines = [x.strip() for x in (stdout or "").splitlines() if x.strip()]
    ident = lines[0] if lines and "@" in lines[0] and len(lines[0]) <= 140 and " " not in lines[0] else f"{user or 'user'}@{host}"
    cwd = clean_cwd(lines[1] if len(lines) > 1 else None)
    system = lines[2][:80] if len(lines) > 2 else ""
    return ident, cwd, system


def trim_history(hist: list[dict]) -> list[dict]:
    """Оставляет последние команды так, чтобы страница не росла без предела."""
    hist = hist[-MAX_ENTRIES:]
    total = sum(len(h.get("out", "")) + len(h.get("cmd", "")) for h in hist)
    while len(hist) > 1 and total > MAX_HIST_CHARS:
        total -= len(hist[0].get("out", "")) + len(hist[0].get("cmd", ""))
        hist = hist[1:]
    return hist


def new_state(*, uid: int, worker: str, sid: str, ident: str, cwd: str, system: str, now: float | None = None) -> dict:
    t = now if now is not None else time.time()
    return {"u": uid, "w": worker, "sid": sid, "id": ident, "cwd": cwd, "home": cwd, "sys": system, "t0": t, "t": t, "h": []}


def tilde(cwd: str | None, home: str | None) -> str:
    """Каталог в виде приглашения bash: домашний — «~», вложенные — «~/sub», остальные — полным путём."""
    cwd, home = (cwd or "/"), (home or "")
    if home and home != "/":
        if cwd == home:
            return "~"
        if cwd.startswith(home.rstrip("/") + "/"):
            return "~" + cwd[len(home.rstrip("/")):]
    return cwd


def check_state(st: dict | None, *, uid: int, worker: str, max_session_s: float, idle_s: float,
                now: float | None = None) -> tuple[dict | None, str | None]:
    """(состояние, причина отказа). Причины: bad (не наше/подделка), max_session, idle_timeout."""
    now = now if now is not None else time.time()
    if not st or st.get("u") != uid or st.get("w") != worker or not isinstance(st.get("h"), list):
        return None, "bad"
    try:
        t0, last = float(st["t0"]), float(st["t"])
    except (KeyError, TypeError, ValueError):
        return None, "bad"
    if now - t0 > max_session_s:
        return None, "max_session"
    if now - last > idle_s:
        return None, "idle_timeout"
    st["cwd"] = clean_cwd(st.get("cwd"))
    st["home"] = clean_cwd(st.get("home"), "")
    return st, None


_SHELL_LINE = re.compile(r"^(-?(?:bash|sh|zsh|dash)): (?:line )?\d+: ", re.M)


def tidy_output(text: str) -> str:
    """Сообщения оболочки как в обычной консоли: «bash: foo: command not found» без служебного «line 2:» от обёртки."""
    return _SHELL_LINE.sub(r"\1: ", text)


class ConnPool:
    """Открытые SSH-соединения сеансов консоли на этом экземпляре координатора: команда не ждёт нового рукопожатия.

    Состояние сеанса по-прежнему в подписанной форме; пул — только ускорение. Запрос, попавший на другой координатор,
    просто откроет своё соединение. Простаивающие соединения закрываются (как и сам сеанс)."""

    def __init__(self):
        self._c: dict[str, tuple[object, float]] = {}

    def take(self, sid: str):
        item = self._c.pop(sid, None)
        if item is None:
            return None
        conn = item[0]
        closed = getattr(conn, "is_closed", None)
        if callable(closed) and closed():
            return None
        return conn

    def put(self, sid: str, conn, now: float | None = None) -> None:
        old = self._c.pop(sid, None)
        if old is not None and old[0] is not conn:
            _close(old[0])
        self._c[sid] = (conn, now if now is not None else time.time())

    def drop(self, sid: str) -> None:
        item = self._c.pop(sid, None)
        if item is not None:
            _close(item[0])

    def sweep(self, idle_s: float, now: float | None = None) -> None:
        now = now if now is not None else time.time()
        for sid in [k for k, (_, t) in self._c.items() if now - t > idle_s]:
            self.drop(sid)

    def __len__(self) -> int:
        return len(self._c)


def _close(conn) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass


REASONS = {"bad": "Сеанс не найден — подключитесь заново.",
           "max_session": "Сеанс завершён: исчерпан лимит времени. Подключитесь заново.",
           "idle_timeout": "Сеанс завершён из-за простоя. Подключитесь заново.",
           "client_closed": "Сеанс SSH завершён."}
