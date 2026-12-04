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

_SKIP_FALLBACK = frozenset({"", "127.0.0.1", "::1", "localhost", "unknown"})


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
    fallback_hosts: tuple[str, ...] = ()


def target_for_worker(w, *, host: str | None = None) -> SshTarget:
    """Сформировать SshTarget для воркера с запасным адресом (например, Tailscale last_addr)."""
    last = (getattr(w, "last_addr", None) or "").strip()
    fallbacks = () if host or last == w.host or last in _SKIP_FALLBACK else (last,)
    return SshTarget(
        host=host or w.host,
        port=w.ssh_port,
        user=w.ssh_user or "",
        key_ref=w.ssh_key_ref if w.auth_method == "key" else None,
        password_ref=w.ssh_key_ref if w.auth_method == "password_ref" else None,
        name=w.name,
        fallback_hosts=fallbacks,
    )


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

    @staticmethod
    def _host_spec(host: str, port: int) -> str:
        return f"[{host}]:{port}" if port != 22 else host

    def _known_arg_for(self, primary_host: str, connect_host: str, port: int):
        """Для запасного адреса принимает только ключ хоста, уже подтверждённый для основного."""
        if self.insecure:
            return None
        if connect_host == primary_host:
            return self._known_arg()
        text = self.known_text()
        if not text.strip():
            return self._known_arg()
        kh = asyncssh.import_known_hosts(text)
        if kh.match(connect_host, connect_host, port)[0]:
            return kh
        trusted = kh.match(primary_host, primary_host, port)[0]
        if not trusted:
            return kh
        seen: set[str] = set()
        lines: list[str] = []
        spec = self._host_spec(connect_host, port)
        for key in trusted:
            pub = key.export_public_key().decode("ascii").strip()
            if pub not in seen:
                seen.add(pub)
                lines.append(f"{spec} {pub}")
        return asyncssh.import_known_hosts("\n".join(lines) + "\n")

    async def connect_with_host(self, t: SshTarget) -> tuple[asyncssh.SSHClientConnection, str]:
        if not self.known_hosts and not self.known_hosts_extra and not self.insecure:
            raise GatewayError("не настроен known_hosts: проверка ключа сервера обязательна")
        base_kwargs: dict[str, Any] = {
            "port": t.port,
            "username": t.user,
            "keepalive_interval": 30,
            "keepalive_count_max": 3,   # оборванное соединение замечается за ~1,5 мин
        }
        try:
            if t.key_ref:
                key = asyncssh.import_private_key(self.secrets.get(t.key_ref).reveal())
                base_kwargs["client_keys"] = [key]
                base_kwargs["agent_path"] = None
            elif t.password_ref:
                base_kwargs["password"] = self.secrets.get(t.password_ref).reveal()
                base_kwargs["client_keys"] = None
            else:
                raise GatewayError("для сервера не задан способ аутентификации")
        except SecretError as e:
            raise GatewayError(f"секрет недоступен: {e}") from None
        except (OSError, asyncssh.Error, ValueError) as e:
            raise GatewayError(f"не удалось подключиться: {type(e).__name__}") from None

        candidates = [t.host] + [fh for fh in t.fallback_hosts if fh and fh != t.host]
        # Сохраняем порядок без дубликатов
        candidates = list(dict.fromkeys(candidates))
        for idx, chost in enumerate(candidates):
            has_more = idx + 1 < len(candidates)
            step_timeout = min(self.timeout, 4.0) if has_more else self.timeout
            kwargs = {
                **base_kwargs,
                "host": chost,
                "known_hosts": self._known_arg_for(t.host, chost, t.port),
                "login_timeout": step_timeout,
                "connect_timeout": step_timeout,
            }
            try:
                conn = await asyncio.wait_for(asyncssh.connect(**kwargs), timeout=step_timeout + 2)
                if chost != t.host:
                    if not self.insecure and self.known_hosts_extra:
                        srv_key = getattr(conn, "get_server_host_key", lambda: None)()
                        if srv_key is not None and hasattr(srv_key, "export_public_key"):
                            pub = srv_key.export_public_key().decode("ascii").strip()
                            self.add_known_host(f"{self._host_spec(chost, t.port)} {pub}")
                    log.info("ssh fallback connected", target=t.name or t.host, primary=t.host, fallback=chost)
                return conn, chost
            except (OSError, asyncssh.Error, asyncio.TimeoutError, ValueError) as e:
                if has_more and isinstance(e, (OSError, asyncio.TimeoutError, asyncssh.ConnectionLost)):
                    continue
                # текст исключения может содержать детали подключения — наружу отдаём только тип
                raise GatewayError(f"не удалось подключиться: {type(e).__name__}") from None
        raise GatewayError("не удалось подключиться")

    async def connect(self, t: SshTarget) -> asyncssh.SSHClientConnection:
        conn, _ = await self.connect_with_host(t)
        return conn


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
