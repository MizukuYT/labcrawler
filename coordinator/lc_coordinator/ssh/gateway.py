"""SSH-шлюз: соединение устанавливает серверная часть координатора (раздел 11.4).

Закрытый ключ берётся из менеджера секретов, живёт в памяти только на время подключения и никогда не
передаётся браузеру, не пишется в журнал и не попадает в ответы API.
"""
from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any

import asyncssh

from lc_common.logging import get_logger, mask_secrets
from lc_coordinator.secret_store import SecretError, SecretProvider
from lc_coordinator.ssh.policy import CommandPolicy, sanitize_input, strip_ansi

log = get_logger(component="ssh-gateway")


class GatewayError(Exception):
    pass


@dataclass
class SshTarget:
    host: str
    port: int
    user: str
    key_ref: str | None
    password_ref: str | None = None
    name: str = ""


class AsyncsshConnector:
    """Подключение через asyncssh. known_hosts обязателен, кроме явно разрешённого стенда."""

    def __init__(self, secrets: SecretProvider, known_hosts: str | None = None, insecure_hostkeys: bool = False,
                 connect_timeout: float = 10.0, known_hosts_extra: str | None = None):
        self.secrets, self.known_hosts, self.insecure = secrets, known_hosts, insecure_hostkeys
        self.known_hosts_extra = known_hosts_extra       # записываемый файл: сюда попадают серверы, добавленные по паролю
        self.timeout = connect_timeout

    def known_text(self) -> str:
        """Все доверенные отпечатки: основной файл (секрет, только чтение) + файл серверов, добавленных через сайт."""
        parts = []
        for p in (self.known_hosts, self.known_hosts_extra):
            if p:
                try:
                    with open(p, encoding="utf-8") as f:
                        parts.append(f.read())
                except OSError:
                    pass
        return "\n".join(parts)

    def add_known_host(self, line: str) -> bool:
        """Доверять отпечатку при первом подключении (строка формата known_hosts). False — записать некуда."""
        if not self.known_hosts_extra or "\n" in line.strip() or not line.strip():
            return False
        try:
            os.makedirs(os.path.dirname(self.known_hosts_extra) or ".", exist_ok=True)
            have = ""
            if os.path.exists(self.known_hosts_extra):
                with open(self.known_hosts_extra, encoding="utf-8") as f:
                    have = f.read()
            if line.strip() in have.splitlines():
                return True
            with open(self.known_hosts_extra, "a", encoding="utf-8", newline="\n") as f:
                f.write(("" if not have or have.endswith("\n") else "\n") + line.strip() + "\n")
            return True
        except OSError:
            return False

    def _known_arg(self):
        if self.insecure:
            return None
        if not self.known_hosts_extra:
            return self.known_hosts                     # как раньше: путь к файлу
        return asyncssh.import_known_hosts(self.known_text())

    async def connect(self, t: SshTarget) -> asyncssh.SSHClientConnection:
        if not self.known_hosts and not self.known_hosts_extra and not self.insecure:
            raise GatewayError("не настроен known_hosts: проверка ключа сервера обязательна")
        kwargs: dict[str, Any] = {"host": t.host, "port": t.port, "username": t.user,
                                  "known_hosts": self._known_arg(),
                                  "login_timeout": self.timeout, "connect_timeout": self.timeout,
                                  "keepalive_interval": 30, "keepalive_count_max": 3}   # оборванное соединение замечается за ~1,5 мин
        try:
            if t.key_ref:
                key = asyncssh.import_private_key(self.secrets.get(t.key_ref).reveal())
                kwargs["client_keys"] = [key]
                kwargs["agent_path"] = None
            elif t.password_ref:
                kwargs["password"] = self.secrets.get(t.password_ref).reveal()
                kwargs["client_keys"] = None
            else:
                raise GatewayError("для сервера не задан способ аутентификации")
            return await asyncio.wait_for(asyncssh.connect(**kwargs), timeout=self.timeout + 2)
        except SecretError as e:
            raise GatewayError(f"секрет недоступен: {e}") from None
        except (OSError, asyncssh.Error, asyncio.TimeoutError, ValueError) as e:
            # текст исключения может содержать детали подключения — наружу отдаём только тип
            raise GatewayError(f"не удалось подключиться: {type(e).__name__}") from None


class TerminalSession:
    """Одна браузерная сессия: ввод проверяется политикой построчно, вывод очищается от ANSI."""

    def __init__(self, conn, process, policy: CommandPolicy, *, max_session_s: float, idle_s: float,
                 on_command=None, clock=time.monotonic):
        self.conn, self.proc, self.policy = conn, process, policy
        self.max_session_s, self.idle_s, self.clock = max_session_s, idle_s, clock
        self.on_command = on_command            # async (kind, line, decision)
        self.started = clock()
        self.last_activity = self.started
        self.line = ""
        self.closed_reason: str | None = None

    # ---------------------------------------------------------------- ввод
    async def feed(self, data: str) -> list[dict]:
        """Принять ввод пользователя. Возвращает события для браузера (например, denied)."""
        events: list[dict] = []
        self.last_activity = self.clock()
        for ch in sanitize_input(data):
            if ch in ("\r", "\n"):
                line, self.line = self.line, ""
                d = self.policy.check(line)
                if line.strip() and self.on_command:
                    await self.on_command("command" if d.allowed else "denied", line, d)
                if d.allowed:
                    self.proc.stdin.write("\r")
                else:
                    self.proc.stdin.write("\x03")       # Ctrl-C: оболочка отбрасывает набранную строку
                    events.append({"type": "denied", "reason": d.message or d.rule, "rule": d.rule})
            elif ch in ("\x7f", "\x08"):
                self.line = self.line[:-1]
                self.proc.stdin.write(ch)
            elif ch == "\x03":
                self.line = ""
                self.proc.stdin.write(ch)
            elif ch == "\x04":
                if not self.line:
                    self.proc.stdin.write(ch)
            else:
                self.line += ch
                self.proc.stdin.write(ch)
        return events

    async def read(self) -> str:
        data = await self.proc.stdout.read(4096)
        self.last_activity = self.clock()
        return strip_ansi(data) if data else ""

    def resize(self, cols: int, rows: int) -> None:
        try:
            self.proc.change_terminal_size(max(20, min(cols, 400)), max(5, min(rows, 200)))
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- лимиты
    def expired(self) -> str | None:
        now = self.clock()
        if now - self.started > self.max_session_s:
            return "max_session"
        if now - self.last_activity > self.idle_s:
            return "idle_timeout"
        return None

    async def close(self, reason: str) -> None:
        self.closed_reason = self.closed_reason or reason
        try:
            self.proc.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.conn.close()
            await asyncio.wait_for(self.conn.wait_closed(), timeout=3)
        except Exception:  # noqa: BLE001
            pass


async def open_terminal(connector, target: SshTarget, policy: CommandPolicy, *, max_session_s: float,
                        idle_s: float, on_command=None, cols: int = 100, rows: int = 30) -> TerminalSession:
    conn = await connector.connect(target)
    try:
        # dumb-терминал: без управляющих последовательностей и интерактивных полноэкранных программ
        proc = await conn.create_process(term_type="dumb", term_size=(cols, rows), encoding="utf-8", errors="replace",
                                         request_pty="force")
    except (asyncssh.Error, OSError) as e:
        conn.close()
        raise GatewayError(f"не удалось открыть оболочку: {type(e).__name__}") from None
    return TerminalSession(conn, proc, policy, max_session_s=max_session_s, idle_s=idle_s, on_command=on_command)
