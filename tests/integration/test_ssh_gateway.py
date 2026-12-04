"""SSH-шлюз: админ-доступ, WebSocket, политика, аудит, идле-таймаут, секреты (раздел 11.4, критерий 14)."""
import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import asyncssh
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.secret_store import SecretProvider
from lc_coordinator.ssh import deploy
from lc_coordinator.ssh.gateway import AsyncsshConnector, GatewayError, SshTarget
from tests.conftest import PASSWORDS


class FakeSshServer:
    """Настоящий SSH-сервер (asyncssh) в отдельном потоке; «оболочка» ведёт себя как bash: эхо, строки по Enter."""

    def __init__(self, tmp_path: Path):
        self.received: list[str] = []
        self.sessions = 0
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.client_key = asyncssh.generate_private_key("ssh-ed25519")
        self.client_key_pem = self.client_key.export_private_key().decode()
        self.key_file = tmp_path / "client-key"
        self.key_file.write_text(self.client_key_pem, encoding="utf-8")
        self.authorized = self.client_key.convert_to_public().export_public_key()
        self.loop = asyncio.new_event_loop()
        self.port = 0
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self._ready.wait(60)          # запас: при нагрузке на машину запуск сервера (генерация ключей) может занять секунды

    def _run(self):
        asyncio.set_event_loop(self.loop)
        outer = self

        class Srv(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def public_key_auth_supported(self):
                return True

            def validate_public_key(self, username, key):
                return key.export_public_key() == outer.authorized

        async def shell(process):
            if process.command:                       # exec-запрос (check_reachable и т.п.)
                outer.received.append("EXEC:" + process.command)
                if process.command == "echo ok":
                    process.stdout.write("ok" + chr(10))
                process.exit(0)
                return
            outer.sessions += 1
            process.stdout.write("welcome\n$ ")
            buf = ""
            while True:
                ch = await process.stdin.read(1)
                if not ch:
                    break
                if ch in ("\r", "\n"):
                    process.stdout.write("\n")
                    outer.received.append(buf)
                    if buf == "exit":
                        break
                    process.stdout.write(f"OUT:{buf}\n$ ")
                    buf = ""
                elif ch == "\x03":
                    buf = ""
                    process.stdout.write("^C\n$ ")
                elif ch in ("\x7f", "\x08"):
                    buf = buf[:-1]
                elif ch == "\x04":
                    if not buf:
                        break
                else:
                    buf += ch
                    process.stdout.write(ch)
            process.exit(0)

        async def start():
            server = await asyncssh.listen("127.0.0.1", 0, server_factory=Srv, server_host_keys=[self.host_key],
                                           process_factory=shell, encoding="utf-8", line_editor=False)
            self.port = server.sockets[0].getsockname()[1]
            self.server = server
            self._ready.set()

        self.loop.run_until_complete(start())
        self.loop.run_forever()

    def stop(self):
        self.loop.call_soon_threadsafe(self.server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture()
def ssh_server(tmp_path):
    s = FakeSshServer(tmp_path)
    yield s
    s.stop()


@pytest.fixture()
def gw(lc_app, engine, ssh_server):
    """Приложение с реальным коннектором + сервер в БД, смотрящий на тестовый SSH."""
    lc_app.state.ssh_connector = AsyncsshConnector(SecretProvider(), insecure_hostkeys=True, connect_timeout=5)
    with Session(engine) as s:
        w = m.Worker(name="w1", host="127.0.0.1", ssh_port=ssh_server.port, ssh_user="downloader",
                     ssh_key_ref=str(ssh_server.key_file), storage_path="/data")
        s.add(w)
        s.commit()
        wid = str(w.id)
    return SimpleNamespace(app=lc_app, wid=wid, srv=ssh_server, engine=engine)


def login(app, role, base="https://testserver"):
    c = TestClient(app, base_url=base)
    r = c.post("/api/auth/login", json={"username": role, "password": PASSWORDS[role]})
    assert r.status_code == 200, r.text
    return c, r.json()["csrf_token"]


def ws_open(c, wid, **kw):
    """Как за TLS-прокси: схема wss передаётся заголовком X-Forwarded-Proto."""
    headers = {"x-forwarded-proto": "https", **kw.pop("headers", {})}
    ck = c.cookies.get("lc_session")
    if ck:                                   # Secure-cookie не отправляется на ws://, за TLS (wss://) отправляется
        headers["cookie"] = f"lc_session={ck}"
    return c.websocket_connect(f"/ws/ssh/{wid}", headers=headers, **kw)


def collect(ws, until, limit=40):
    """Читает кадры, пока until(frames) не станет истинным."""
    frames = []
    for _ in range(limit):
        frames.append(ws.receive_json())
        if until(frames):
            break
    return frames


def text_of(frames):
    return "".join(f.get("data", "") for f in frames if f["type"] == "output")


def audit_actions(engine):
    with Session(engine) as s:
        return [(a.action, a.actor, a.details) for a in s.query(m.AuditLog).order_by(m.AuditLog.id)]


def test_only_administrators_can_connect(gw):
    for role in ("viewer", "operator"):
        c, _ = login(gw.app, role)
        with pytest.raises(WebSocketDisconnect) as e:
            with ws_open(c, gw.wid):
                pass
        assert e.value.code == 4403                                         # критерий 14: роль
    anon = TestClient(gw.app, base_url="https://testserver")
    with pytest.raises(WebSocketDisconnect) as e:
        with ws_open(anon, gw.wid):
            pass
    assert e.value.code == 4401
    assert any(a[0] == "ssh.denied_role" for a in audit_actions(gw.engine))
    assert gw.srv.sessions == 0                                              # до SSH дело не дошло


def test_plain_ws_and_foreign_origin_rejected(gw):
    c, _ = login(gw.app, "administrator")
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(f"/ws/ssh/{gw.wid}"):                        # без X-Forwarded-Proto/wss
            pass
    assert e.value.code == 4400                                              # без TLS (wss) не работает
    c, _ = login(gw.app, "administrator")
    with pytest.raises(WebSocketDisconnect) as e:
        with ws_open(c, gw.wid, headers={"origin": "https://evil.example"}):
            pass
    assert e.value.code == 4403                                              # CSWSH


def test_wrong_csrf_in_first_message(gw):
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": "wrong"})
        assert ws.receive_json()["type"] == "error"
    assert gw.srv.sessions == 0


def test_session_runs_commands_and_is_audited(gw):
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        ready = ws.receive_json()
        assert ready["type"] == "ready" and ready["server"] == "w1" and ready["max_session_s"] == 900
        ws.send_json({"type": "input", "data": "echo hi\r"})
        frames = collect(ws, lambda f: "OUT:echo hi" in text_of(f))
        assert "welcome" in text_of(frames) or "OUT:echo hi" in text_of(frames)
        ws.send_json({"type": "close"})
        frames = collect(ws, lambda f: f[-1]["type"] == "closed")
        assert frames[-1]["reason"] == "client_closed"
    time.sleep(0.3)
    acts = audit_actions(gw.engine)
    names = [a[0] for a in acts]
    assert names.count("ssh.open") == 1 and "ssh.close" in names
    cmd = next(a for a in acts if a[0] == "ssh.command")
    assert cmd[1] == "administrator" and cmd[2]["command"] == "echo hi"
    assert gw.srv.received == ["echo hi"]


def test_dangerous_command_blocked_and_never_reaches_server(gw):
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        assert ws.receive_json()["type"] == "ready"
        ws.send_json({"type": "input", "data": "rm -rf /\r"})
        frames = collect(ws, lambda f: any(x["type"] == "denied" for x in f))
        den = next(x for x in frames if x["type"] == "denied")
        assert den["rule"] == "rm_root"
        ws.send_json({"type": "input", "data": "ls\r"})                      # после блокировки сессия работает
        collect(ws, lambda f: "OUT:ls" in text_of(f))
        ws.send_json({"type": "close"})
        collect(ws, lambda f: f[-1]["type"] == "closed")
    time.sleep(0.3)
    assert "rm -rf /" not in gw.srv.received and gw.srv.received == ["ls"]   # строка не дошла до оболочки
    acts = audit_actions(gw.engine)
    assert any(a[0] == "ssh.command_denied" and a[2]["command"] == "rm -rf /" and a[2]["rule"] == "rm_root" for a in acts)


def test_history_and_tab_keys_are_dropped(gw):
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        ws.receive_json()
        ws.send_json({"type": "input", "data": "\x1b[A\x1b[A\tls\r"})
        collect(ws, lambda f: "OUT:ls" in text_of(f))
        ws.send_json({"type": "close"})
        collect(ws, lambda f: f[-1]["type"] == "closed")
    assert gw.srv.received == ["ls"]


def closed_with(gw, reason, wait_s=10.0):
    """Запись аудита о закрытии сессии с нужной причиной (ждём: запись делает сервер после закрытия кадра)."""
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        if any(a[0] == "ssh.close" and a[2]["reason"] == reason for a in audit_actions(gw.engine)):
            return True
        time.sleep(0.2)
    return False


def test_idle_session_is_terminated(gw):
    gw.app.state.settings.ssh_idle_s = 1.0
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        ws.receive_json()
        try:
            frames = collect(ws, lambda f: f[-1]["type"] == "closed", limit=60)
            assert frames[-1]["reason"] == "idle_timeout"
        except WebSocketDisconnect:
            pass            # кадр closed шлюз шлёт по возможности (при нагрузке соединение может закрыться раньше); решающее — аудит
        # аудит проверяем, пока клиент ещё не закрыл соединение: тестовый клиент при выходе отменяет серверную задачу,
        # и запись аудита в её finally могла бы не успеть
        assert closed_with(gw, "idle_timeout")


def test_session_has_maximum_lifetime(gw):
    gw.app.state.settings.ssh_idle_s = 100.0
    gw.app.state.settings.ssh_max_session_s = 1.0
    c, csrf = login(gw.app, "administrator")
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        ws.receive_json()
        try:
            frames = collect(ws, lambda f: f[-1]["type"] == "closed", limit=80)
            assert frames[-1]["reason"] == "max_session"
        except WebSocketDisconnect:
            pass            # кадр closed — по возможности; решающее — запись аудита
        assert closed_with(gw, "max_session")


def test_no_secrets_in_frames_audit_events_or_api(gw):
    c, csrf = login(gw.app, "administrator")
    seen = []
    with ws_open(c, gw.wid) as ws:
        ws.send_json({"type": "auth", "csrf": csrf})
        seen.append(ws.receive_json())
        ws.send_json({"type": "input", "data": "echo password=hunter2\r"})
        seen += collect(ws, lambda f: "OUT:" in text_of(f))
        ws.send_json({"type": "close"})
        seen += collect(ws, lambda f: f[-1]["type"] == "closed")
    time.sleep(0.3)
    key_body = [ln for ln in gw.srv.client_key_pem.splitlines() if ln and "-----" not in ln][0]
    dump = str(seen) + str(audit_actions(gw.engine)) + c.get("/api/workers").text + c.get(f"/api/workers/{gw.wid}").text
    with Session(gw.engine) as s:
        dump += str([(e.message, e.data) for e in s.query(m.Event)])
    assert key_body not in dump and "PRIVATE KEY" not in dump                # ключ нигде не светится
    assert "hunter2" not in str([a[2] for a in audit_actions(gw.engine) if a[0] == "ssh.command"])   # секрет в команде замаскирован


def test_host_key_verification_is_mandatory(gw):
    conn = AsyncsshConnector(SecretProvider(), known_hosts=None, insecure_hostkeys=False)
    t = SshTarget("127.0.0.1", gw.srv.port, "u", str(gw.srv.key_file))
    with pytest.raises(GatewayError) as e:
        asyncio.run(conn.connect(t))
    assert "known_hosts" in str(e.value)


def test_connect_errors_do_not_leak_details(gw):
    conn = AsyncsshConnector(SecretProvider(), insecure_hostkeys=True, connect_timeout=2)
    for t in (SshTarget("127.0.0.1", 1, "u", str(gw.srv.key_file)),                       # порт закрыт
              SshTarget("127.0.0.1", gw.srv.port, "u", "/no/such/key"),                    # секрет недоступен
              SshTarget("127.0.0.1", gw.srv.port, "u", None)):                              # нет аутентификации
        with pytest.raises(GatewayError) as e:
            asyncio.run(conn.connect(t))
        assert "PRIVATE" not in str(e.value) and "BEGIN" not in str(e.value)


def test_check_endpoint_and_unreachable_alert(gw):
    c, csrf = login(gw.app, "administrator")
    h = {"X-CSRF-Token": csrf}
    r = c.post(f"/api/workers/{gw.wid}/check", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["latency_ms"] > 0
    with Session(gw.engine) as s:
        w = s.get(m.Worker, __import__("uuid").UUID(gw.wid))
        w.ssh_port = 1
        s.commit()
    r = c.post(f"/api/workers/{gw.wid}/check", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is False and r.json()["error"]
    from lc_coordinator.services import alerts
    with Session(gw.engine) as s:
        assert [e.error_code for e in alerts.open_alerts(s)] == ["worker_unreachable"]
    co, ho = login(gw.app, "operator")
    assert co.post(f"/api/workers/{gw.wid}/check", headers={"X-CSRF-Token": ho}).status_code == 403


def test_rotate_token_revokes_old_and_issues_enrollment(gw):
    from lc_coordinator.security import issue_agent_token
    with Session(gw.engine) as s:
        w = s.get(m.Worker, __import__("uuid").UUID(gw.wid))
        old = issue_agent_token(s, w)
        s.commit()
    agent = TestClient(gw.app, base_url="https://testserver")
    hb = lambda tok: agent.post(f"/api/workers/{gw.wid}/heartbeat", headers={"Authorization": f"Bearer {tok}", "X-Agent-Api": "1"},
                                json={"agent_version": "1.0.0"})
    assert hb(old).status_code == 200
    c, csrf = login(gw.app, "administrator")
    r = c.post(f"/api/workers/{gw.wid}/rotate-token", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200 and r.json()["enrollment_token"]
    assert hb(old).status_code == 401                                         # старый токен отозван
    reg = agent.post("/api/workers/register", headers={"X-Agent-Api": "1"},
                     json={"name": "w1", "enrollment_token": r.json()["enrollment_token"], "agent_version": "1.0.0"})
    assert reg.status_code == 200 and hb(reg.json()["token"]).status_code == 200
    assert any(a[0] == "worker.rotate_token" for a in audit_actions(gw.engine))
    cv, hv = login(gw.app, "operator")
    assert cv.post(f"/api/workers/{gw.wid}/rotate-token", headers={"X-CSRF-Token": hv}).status_code == 403


def test_ssh_page_admin_only(gw):
    ca, _ = login(gw.app, "administrator")
    r = ca.get(f"/ssh/{gw.wid}")
    assert r.status_code == 200 and 'src="/static/ssh.js' in r.text and "<script>" not in r.text.lower() and "Не подключено" in r.text and "Подключиться по SSH" in r.text
    assert 'name="command"' not in r.text                           # поле команды появляется только после нажатия «Подключиться»
    co, _ = login(gw.app, "operator")
    assert co.get(f"/ssh/{gw.wid}").status_code == 403
    assert co.get("/ssh").status_code == 403


# ------------------------------------------------------------------ deploy (поддельное соединение)

class FakeSftpFile:
    def __init__(self, store, path):
        self.store, self.path = store, path

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def write(self, data):
        self.store[self.path] = data


class FakeSftp:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def put(self, src, dst):
        self.conn.puts.append((src, dst))

    def open(self, path, mode):
        return FakeSftpFile(self.conn.files, path)

    async def chmod(self, path, mode):
        self.conn.chmods.append((path, mode))


class FakeConn:
    def __init__(self, fail_systemd=False, build="b1"):
        self.cmds, self.puts, self.files, self.chmods, self.closed = [], [], {}, [], False
        self.fail_systemd, self.build = fail_systemd, build

    async def run(self, cmd, check=False):
        self.cmds.append(cmd)
        code = 1 if (self.fail_systemd and "systemctl" in cmd) else 0
        out = self.build + "\n" if "local_build_id" in cmd else "ok\n"
        return SimpleNamespace(exit_status=code, stdout=out, stderr="")

    def start_sftp_client(self):
        return FakeSftp(self)

    def close(self):
        self.closed = True


class FakeConnector:
    def __init__(self, conn):
        self.conn = conn

    async def connect(self, target):
        return self.conn


def test_deploy_never_puts_token_into_commands_and_quotes_input():
    conn = FakeConn(build="b1")
    t = SshTarget("h", 22, "u", "/k", name="w")
    res = asyncio.run(deploy.install_or_update_agent(
        FakeConnector(conn), t, bundle=b"TARGZ", build_id="b1", coordinator_url="https://coord:8443",
        agent_name="a;rm -rf /", storage_path="/data/vid eos", enroll_token="SECRET-ENROLL-TOKEN", ca_pem="CERT",
        requirements=("httpx>=0.27", "psutil>=6.0")))
    assert res.ok and conn.closed and res.mode == "systemd" and res.build_id == "b1"
    assert not any("SECRET-ENROLL-TOKEN" in c for c in conn.cmds)            # токен только через SFTP
    assert conn.files["lc-agent/enroll.token"] == "SECRET-ENROLL-TOKEN"
    assert ("lc-agent/enroll.token", 0o600) in conn.chmods and ("lc-agent/run-agent.sh", 0o700) in conn.chmods
    assert conn.files["lc-agent/app/bundle-b1.tar.gz"] == b"TARGZ" and conn.files["lc-agent/ca.crt"] == "CERT"
    assert any("'/data/vid eos'" in c for c in conn.cmds)                    # пути экранированы
    script = conn.files["lc-agent/run-agent.sh"]
    assert "'a;rm -rf /'" in script and "--storage '/data/vid eos'" in script and "SECRET-ENROLL-TOKEN" not in script
    assert "--enroll-token-file" in script and "--ca-file" in script and script.startswith("#!/bin/sh")
    unit = conn.files[".config/systemd/user/lc-agent.service"]
    assert "NoNewPrivileges=true" in unit and "User=root" not in unit        # агент без root
    assert any("daemon-reload" in c for c in conn.cmds)
    assert any("pip install" in c and "httpx>=0.27" in c for c in conn.cmds)
    assert any("rm -f" in c and "lc-agent/state/state.json" in c for c in conn.cmds)   # новая регистрация: старое состояние агента удалено


def test_update_without_enrollment_token_keeps_agent_registration():
    conn = FakeConn(build="b3")
    res = asyncio.run(deploy.install_or_update_agent(FakeConnector(conn), SshTarget("h", 22, "u", "/k"), bundle=b"x", build_id="b3",
                                                     coordinator_url="https://c", agent_name="a", storage_path="/d", enroll_token=None))
    assert res.ok and not any("state.json" in c for c in conn.cmds)          # обновление без токена: регистрация сохраняется


def test_deploy_fallback_without_systemd_and_failure_reporting():
    conn = FakeConn(fail_systemd=True, build="b2")
    res = asyncio.run(deploy.install_or_update_agent(FakeConnector(conn), SshTarget("h", 22, "u", "/k"), bundle=b"x",
                                                     build_id="b2", coordinator_url="https://c", agent_name="a",
                                                     storage_path="/d", enroll_token=None))
    assert res.ok and res.mode == "nohup" and any(s.get("mode") == "nohup" for s in res.steps)
    assert "lc-agent/enroll.token" not in conn.files and "--enroll-token-file" not in conn.files["lc-agent/run-agent.sh"]
    assert not any("pkill" in c for c in conn.cmds)                          # остановка по PID-файлу, а не по шаблону имени
    assert any("agent.pid" in c for c in conn.cmds)

    class Boom(FakeConnector):
        async def connect(self, target):
            raise GatewayError("не удалось подключиться: TimeoutError")

    res = asyncio.run(deploy.install_or_update_agent(Boom(None), SshTarget("h", 22, "u", "/k"), bundle=b"x", build_id="b",
                                                     coordinator_url="https://c", agent_name="a", storage_path="/d",
                                                     enroll_token=None))
    assert not res.ok and "TimeoutError" in res.error


def test_deploy_refuses_when_installed_code_does_not_match_the_build():
    conn = FakeConn(build="DIFFERENT")
    res = asyncio.run(deploy.install_or_update_agent(FakeConnector(conn), SshTarget("h", 22, "u", "/k"), bundle=b"x",
                                                     build_id="b3", coordinator_url="https://c", agent_name="a",
                                                     storage_path="/d", enroll_token=None))
    assert not res.ok and "не совпала" in res.error and not any("systemctl" in c for c in conn.cmds)   # агент не запускался
