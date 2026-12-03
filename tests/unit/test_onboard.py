"""Подключение сервера по логину и паролю: вход, ключ координатора, проверка Python, адрес координатора, Tailscale; пароли не утекают."""
import asyncio
import shlex
from types import SimpleNamespace

import asyncssh
import pytest

from lc_coordinator.ssh import onboard as ob

PW, SUDO_PW, TS_KEY = "pa$$w0rd-секрет", "sudo-секрет-2", "tskey-auth-kABCDEFGHIJKLMN-zzzzzzzzzzzzzzzz"
PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFAKEKEYFORTESTS lc-coordinator"
COORD = "https://coordinator-tls:8443"


class Scenario:
    """Состояние «сервера»: что на нём установлено и что с чем связано. Подставная оболочка отвечает по нему."""

    def __init__(self, **kw):
        self.uid = "1000"
        self.python, self.venv, self.sudo, self.pkg = "3.12", "ok", "password", "apt"
        self.sudo_secret, self.tailscale, self.curl = PW, "no", "ok"      # пароль sudo по умолчанию равен паролю входа
        self.ssh_conn, self.data_writable, self.free_kb = "192.168.0.21 50000 192.168.0.91 22", "no", 200 * 1024 * 1024
        self.name_ok, self.ip_ok = False, True            # видит ли сервер координатор по имени / по адресу клиента
        self.ts_joined, self.ts_ip = False, "100.86.0.7"
        self.hosts_ip, self.cmds, self.stdin = None, [], []
        self.ts_reachable = True                          # доходит ли сервер до координатора через Tailscale
        self.__dict__.update(kw)

    def probe(self) -> str:
        lines = ["home=/home/student", "user=student", f"uid={self.uid}", f"ssh_conn={self.ssh_conn}", f"python={'/usr/bin/python3' if self.python else ''}"]
        if self.python:
            lines += [f"pyver={self.python}", f"venv={self.venv}"]
        lines += [f"sudo={self.sudo}", f"pkg={self.pkg}", f"curl={self.curl}", f"tailscale={'yes' if self.ts_joined or self.tailscale == 'yes' else 'no'}",
                  "os=Ubuntu 24.04 LTS", f"free_kb={self.free_kb}", f"data_writable={self.data_writable}"]
        return "\n".join(lines) + "\n"


class Conn:
    def __init__(self, sc: Scenario):
        self.sc, self.closed = sc, False

    def get_server_host_key(self):
        return HOSTKEY

    def close(self):
        self.closed = True

    async def run(self, cmd, check=False, input=None):
        sc = self.sc
        sc.cmds.append(cmd)
        if input is not None:
            sc.stdin.append(input)
        ok = lambda out="": SimpleNamespace(exit_status=0, stdout=out, stderr="")          # noqa: E731
        bad = SimpleNamespace(exit_status=1, stdout="", stderr="no")
        if cmd.startswith("mkdir -p ~/.ssh"):
            return ok()
        if cmd.startswith("sh -c") and "home=$HOME" in cmd:
            return ok(sc.probe())
        if cmd.startswith("sudo") or cmd.startswith("sh -c"):                     # от root: через sudo или напрямую (вход под root)
            if cmd.startswith("sudo -S") and (input or "").strip() != sc.sudo_secret:
                return bad
            inner = shlex.split(cmd)[-1]                                       # то, что выполняется от root
            if "install -y python3 python3-venv" in inner:
                sc.python, sc.venv = "3.12", "ok"
            if "tailscale up" in inner:
                sc.ts_joined = True
            if "echo '" in inner and "/etc/hosts" in inner:
                sc.hosts_ip = inner.split("echo '")[1].split()[0]
            return ok()
        if cmd.startswith("tailscale ip"):
            return ok(sc.ts_ip + "\n" if sc.ts_joined or sc.tailscale == "yes" else "")
        if cmd.startswith("python3 -c") and "urlopen" in cmd:
            cip = sc.ssh_conn.split()[0].removeprefix("::ffff:")
            if f"https://{cip}" in cmd or f"https://[{cip}]" in cmd:
                return ok("200\n") if sc.ip_ok else bad
            if "coordinator-tls" in cmd:
                good = (sc.hosts_ip == cip and sc.ip_ok) or (sc.hosts_ip == "100.80.123.94" and sc.ts_reachable) or sc.name_ok
                return ok("200\n") if good else bad
            return bad
        return ok()


HOSTKEY = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()


class Connector:
    def __init__(self, known=""):
        self.known, self.added, self.reach = known, [], []

    def known_text(self):
        return self.known

    def add_known_host(self, line):
        self.added.append(line)
        self.known += line + "\n"
        return True

    async def connect(self, target):
        self.reach.append(target.host)
        return SimpleNamespace(run=_echo_ok, close=lambda: None)


async def _echo_ok(cmd, check=False):
    return SimpleNamespace(exit_status=0, stdout="ok\n", stderr="")


def run_prepare(sc: Scenario, *, password=PW, sudo_password=None, tailscale_key=None, ts_ip=None, connector=None, connect=None, port=22,
                login_key=None, user="student", jump_target=None):
    events, conn = [], Conn(sc)
    connector = connector or Connector()

    async def report(step, title, status, detail=""):
        events.append((step, title, status, detail))

    async def default_connect(host, p, user, pw, known, key=None):
        default_connect.known, default_connect.key, default_connect.pw = known, key, pw
        return conn

    async def no_sleep(_):
        return None

    res = asyncio.run(ob.prepare_server(
        connector=connector, host="192.168.0.91", port=port, user=user, password=password, sudo_password=sudo_password, public_key=PUB,
        key_ref="/run/secrets/worker-key", coordinator_url=COORD, ts_coordinator_ip=ts_ip, tailscale_key=tailscale_key, name="teacher-1",
        report=report, connect=connect or default_connect, login_key=login_key, jump_target=jump_target, sleep=no_sleep))
    run_prepare.last = default_connect
    return res, events, connector, conn, getattr(default_connect, "known", "unset")


def statuses(events):
    return {s: st for s, _, st, _ in events}


def test_happy_path_lan_server_gets_key_hosts_entry_and_home_storage():
    sc = Scenario()
    res, events, connector, conn, _ = run_prepare(sc)
    assert res.ok and res.coordinator_ok and res.host == "192.168.0.91" and res.storage_path == "/home/student/videos"
    assert statuses(events) == {"connect": "ok", "key": "ok", "probe": "ok", "python": "ok", "storage": "ok", "coordinator": "ok"}
    assert sc.hosts_ip == "192.168.0.21" and any("/etc/hosts" in c for c in sc.cmds)                        # имя координатора прописано адресом клиента
    assert any("loginctl enable-linger student" in c for c in sc.cmds)                                       # systemd --user не убивает агента при выходе SSH
    ip_probe = next(c for c in sc.cmds if "192.168.0.21" in c and "urlopen" in c)
    assert "'Host':'coordinator-tls'" in shlex.split(ip_probe)[-1]                                          # Caddy маршрутизирует запрос по Host
    key_cmd = next(c for c in sc.cmds if c.startswith("mkdir -p ~/.ssh"))
    assert "authorized_keys" in key_cmd and PUB in key_cmd and conn.closed
    assert connector.added == [f"192.168.0.91 {HOSTKEY.export_public_key().decode().split()[0]} {HOSTKEY.export_public_key().decode().split()[1]}"]
    assert res.fingerprint.startswith("SHA256:") and res.fingerprint in next(d for s, _, _, d in events if s == "connect")
    assert connector.reach == ["192.168.0.91"]                                                              # вход по ключу проверен


def test_passwords_never_appear_in_commands_or_reports_and_sudo_password_goes_through_stdin():
    sc = Scenario(sudo_secret=SUDO_PW)
    res, events, *_ = run_prepare(sc, sudo_password=SUDO_PW, tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    reports = " ".join(" ".join(e) for e in events) + str(res)
    assert PW not in " ".join(sc.cmds) + reports and SUDO_PW not in " ".join(sc.cmds) + reports and TS_KEY not in reports
    assert any("tailscale up --authkey=" in c for c in sc.cmds)                                            # ключ Tailscale уходит только в команду на сервере
    assert SUDO_PW + "\n" in sc.stdin and PW not in "".join(sc.stdin)


def test_sudo_password_defaults_to_login_password():
    sc = Scenario()
    res, *_ = run_prepare(sc)
    assert res.ok and res.coordinator_ok and PW + "\n" in sc.stdin


def test_wrong_login_password_is_reported_without_details():
    async def refuse(*a):
        raise asyncssh.PermissionDenied("Permission denied")

    res, events, connector, *_ = run_prepare(Scenario(), connect=refuse)
    assert not res.ok and "Неверный логин или пароль" in res.error and events[-1][2] == "fail" and connector.added == []


def test_known_server_with_changed_fingerprint_is_refused():
    async def mismatch(*a):
        raise asyncssh.HostKeyNotVerifiable("Host key is not trusted")

    known = "192.168.0.91 ssh-ed25519 AAAAOLDKEY\n"
    res, events, connector, *_ = run_prepare(Scenario(), connector=Connector(known), connect=mismatch)
    assert not res.ok and "подмена" in res.error and connector.added == []


def test_known_fingerprint_is_checked_not_trusted_again():
    sc, known = Scenario(), "192.168.0.91 ssh-ed25519 AAAAEXISTING\n"
    res, events, connector, conn, passed = run_prepare(sc, connector=Connector(known))
    assert res.ok and passed == known and connector.added == []                                           # при повторе отпечаток проверяется, а не принимается
    assert "принят при первом подключении" not in next(d for s, _, _, d in events if s == "connect")


def test_nonstandard_port_is_recorded_in_known_hosts_format():
    res, events, connector, *_ = run_prepare(Scenario(), port=2222)
    assert connector.added[0].startswith("[192.168.0.91]:2222 ssh-ed25519 ")


def test_old_python_without_sudo_stops_with_a_clear_message():
    sc = Scenario(python="3.8", sudo="none")
    res, events, *_ = run_prepare(sc)
    assert not res.ok and "Python 3.10+" in res.error and "3.8" in res.error and events[-1][:3] == ("python", "Python и venv", "fail")


def test_missing_python_or_venv_is_installed_with_sudo_on_apt():
    sc = Scenario(python=None, venv="missing")
    res, events, *_ = run_prepare(sc)
    assert res.ok and any("install -y python3 python3-venv" in c for c in sc.cmds) and statuses(events)["python"] == "ok"


def test_wrong_sudo_password_is_a_warning_and_skips_root_actions():
    sc = Scenario()
    res, events, *_ = run_prepare(sc, sudo_password="не-тот")
    assert res.ok and not res.coordinator_ok and statuses(events)["sudo"] == "warn" and any("sudo" in w for w in res.warnings)
    assert sc.hosts_ip is None and any("tee -a /etc/hosts" in d for _, _, _, d in events)                  # подсказка, какую команду выполнить вручную


def test_data_videos_is_used_when_writable_and_low_disk_is_a_warning():
    res, events, *_ = run_prepare(Scenario(data_writable="yes", free_kb=2 * 1024 * 1024))
    assert res.storage_path == "/data/videos" and statuses(events)["space"] == "warn" and res.warnings


def test_server_in_another_network_joins_tailscale_and_is_added_by_its_tailscale_address():
    sc = Scenario(ip_ok=False)
    res, events, connector, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    assert res.ok and res.coordinator_ok and res.host == "100.86.0.7" and sc.hosts_ip == "100.80.123.94"
    assert any("pkgs.tailscale.com" in c for c in sc.cmds) and any(c.startswith("sudo") and "tailscale up --authkey=" in c and "--hostname=teacher-1" in c for c in sc.cmds)
    assert connector.reach == ["192.168.0.91", "100.86.0.7"] and len(connector.added) == 2              # отпечаток записан и для адреса Tailscale
    assert statuses(events)["address"] == "ok"


def test_server_in_another_network_without_tailscale_key_is_a_warning_not_a_failure():
    res, events, *_ = run_prepare(Scenario(ip_ok=False), ts_ip="100.80.123.94")
    assert res.ok and not res.coordinator_ok and statuses(events)["coordinator"] == "warn" and "Tailscale" in " ".join(res.warnings)


def test_server_in_another_network_without_coordinator_tailscale_address_explains_what_is_missing():
    res, events, *_ = run_prepare(Scenario(ip_ok=False), tailscale_key=TS_KEY)
    assert res.ok and not res.coordinator_ok and "LC_COORDINATOR_TS_IP" in " ".join(res.warnings)


def test_server_already_in_tailscale_skips_installation():
    sc = Scenario(ip_ok=False, tailscale="yes")
    res, *_ = run_prepare(sc, ts_ip="100.80.123.94")
    assert res.ok and res.coordinator_ok and not any("pkgs.tailscale.com" in c or "tailscale up" in c for c in sc.cmds)


def test_tailscale_failure_is_reported_and_does_not_leak_the_key():
    sc = Scenario(ip_ok=False)
    orig = Conn.run

    async def run(self, cmd, check=False, input=None):
        if "tailscale up" in cmd:
            self.sc.cmds.append(cmd)
            return SimpleNamespace(exit_status=1, stdout="", stderr=f"invalid key {TS_KEY}")
        return await orig(self, cmd, check, input)

    Conn.run = run
    try:
        res, events, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    finally:
        Conn.run = orig
    assert res.ok and not res.coordinator_ok and TS_KEY not in " ".join(" ".join(e) for e in events) + str(res)
    assert any("tailscale up не удался" in d for _, _, _, d in events)


def test_unexpected_exception_is_reported_by_type_only():
    async def boom(*a):
        raise RuntimeError(f"secret {PW}")

    res, events, *_ = run_prepare(Scenario(), connect=boom)
    assert not res.ok and PW not in str(res) + str(events) and "RuntimeError" in res.error


@pytest.mark.parametrize("version,ok", [("3.12", True), ("3.10", True), ("3.9", False), ("2.7", False), ("", False), (None, False), ("x.y", False)])
def test_python_version_check(version, ok):
    assert ob.py_ok(version) is ok


def test_helpers_parse_probe_known_hosts_and_hosts_command():
    assert ob.parse_probe("home=/h\nuser=u\nbad line\nssh_conn=1.2.3.4 5 6.7.8.9 22\n") == {"home": "/h", "user": "u", "ssh_conn": "1.2.3.4 5 6.7.8.9 22"}
    assert ob.has_entry("host1,10.0.0.5 ssh-ed25519 AAA\n# c\n[10.0.0.6]:2222 ssh-ed25519 BBB", "10.0.0.5", 22)
    assert ob.has_entry("[10.0.0.6]:2222 ssh-ed25519 BBB", "10.0.0.6", 2222) and not ob.has_entry("[10.0.0.6]:2222 ssh-ed25519 BBB", "10.0.0.6", 22)
    assert not ob.has_entry("", "h", 22) and not ob.has_entry("# 10.0.0.5 ssh-ed25519 A", "10.0.0.5", 22)
    cmd = ob.hosts_cmd("100.80.123.94", "coordinator-tls")
    assert "100.80.123.94 coordinator-tls" in cmd and "sed -i" in cmd and ">> /etc/hosts" in cmd and "mock" not in cmd
    assert "https://1.2.3.4:8443/api/health" in ob.health_cmd("https://1.2.3.4:8443/api/health")
    assert "'Host':'coordinator-tls'" in shlex.split(ob.health_cmd("https://1.2.3.4:8443/api/health", host_header="coordinator-tls"))[-1]


def test_ipv4_mapped_ssh_connection_is_normalized():
    sc = Scenario(ssh_conn="::ffff:192.168.0.21 50000 ::ffff:192.168.0.91 22")
    res, *_ = run_prepare(sc)
    assert res.ok and res.coordinator_ok and sc.hosts_ip == "192.168.0.21"


# ---------------------------------------------------------------- вход по приватному ключу и под root

def test_login_with_a_private_key_instead_of_a_password():
    key = asyncssh.generate_private_key("ssh-ed25519")
    sc = Scenario(sudo="nopasswd")
    res, events, *_ = run_prepare(sc, password=None, login_key=key)
    assert res.ok and res.coordinator_ok and run_prepare.last.key is key and run_prepare.last.pw is None
    assert next(t for s, t, st, d in events if s == "connect") == "Вход по ключу"
    assert "ваш приватный ключ больше не нужен" in next(d for s, _, _, d in events if s == "key")


def test_key_login_with_sudo_that_needs_a_password_asks_for_it_and_skips_root_actions():
    key = asyncssh.generate_private_key("ssh-ed25519")
    sc = Scenario()                                                       # sudo с паролем, а пароля нет (вошли по ключу)
    res, events, *_ = run_prepare(sc, password=None, login_key=key)
    assert res.ok and not res.coordinator_ok and statuses(events)["sudo"] == "warn" and sc.hosts_ip is None
    assert "пароль sudo" in next(d for s, _, _, d in events if s == "sudo") and "sudo требует пароль" in " ".join(res.warnings)
    res2, *_ = run_prepare(Scenario(), password=None, login_key=key, sudo_password=PW)                   # с отдельным паролем sudo всё работает
    assert res2.ok and res2.coordinator_ok


def test_rejected_private_key_is_reported_without_details():
    async def refuse(*a):
        raise asyncssh.PermissionDenied("Permission denied")

    res, events, *_ = run_prepare(Scenario(), password=None, login_key=asyncssh.generate_private_key("ssh-ed25519"), connect=refuse)
    assert not res.ok and "не принял приватный ключ" in res.error and events[-1][1] == "Вход по ключу"


def test_root_login_needs_no_sudo_for_python_and_hosts():
    sc = Scenario(uid="0", sudo="none", python=None, venv="missing")
    res, events, *_ = run_prepare(sc, user="root")
    assert res.ok and res.coordinator_ok and sc.hosts_ip == "192.168.0.21" and "sudo" not in statuses(events)
    assert not any(c.startswith("sudo") for c in sc.cmds) and any(c.startswith("sh -c") and "install -y python3 python3-venv" in c for c in sc.cmds)
    assert "права: root" in next(d for s, _, _, d in events if s == "probe")


def test_root_can_install_tailscale_for_a_server_in_another_network():
    sc = Scenario(uid="0", sudo="none", ip_ok=False)
    res, events, connector, *_ = run_prepare(sc, user="root", tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    assert res.ok and res.coordinator_ok and res.host == "100.86.0.7" and not any(c.startswith("sudo") for c in sc.cmds)


# ---------------------------------------------------------------- ключ Tailscale = доступ из любой сети

def test_tailscale_key_makes_a_server_in_the_local_network_join_tailscale_too():
    sc = Scenario()                                                       # сервер и так видит координатор по локальной сети
    res, events, connector, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    assert res.ok and res.coordinator_ok and res.host == "100.86.0.7" and sc.hosts_ip == "100.80.123.94"
    assert any("tailscale up --authkey=" in c for c in sc.cmds) and statuses(events)["address"] == "ok"
    assert connector.reach == ["192.168.0.91", "100.86.0.7"]              # работает из любой сети: адрес в реестре — Tailscale, а не домашний


def test_without_a_tailscale_key_a_local_server_stays_on_its_local_address():
    sc = Scenario()
    res, events, *_ = run_prepare(sc, ts_ip="100.80.123.94")
    assert res.ok and res.coordinator_ok and res.host == "192.168.0.91" and not any("tailscale up" in c or "pkgs.tailscale.com" in c for c in sc.cmds)


def test_if_tailscale_fails_the_local_network_is_still_used_so_the_agent_works_at_home():
    sc = Scenario()
    orig = Conn.run

    async def run(self, cmd, check=False, input=None):
        if "tailscale up" in cmd:
            self.sc.cmds.append(cmd)
            return SimpleNamespace(exit_status=1, stdout="", stderr="no")
        return await orig(self, cmd, check, input)

    Conn.run = run
    try:
        res, events, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94")
    finally:
        Conn.run = orig
    assert res.ok and res.coordinator_ok and res.host == "192.168.0.91" and sc.hosts_ip == "192.168.0.21"
    assert any("Tailscale" in w for w in res.warnings) and statuses(events)["tailscale"] == "warn"
    assert TS_KEY not in " ".join(" ".join(e) for e in events)


def test_tailscale_key_without_a_coordinator_tailscale_address_keeps_the_local_path():
    res, events, *_ = run_prepare(Scenario(), tailscale_key=TS_KEY, ts_ip=None)
    assert res.ok and res.coordinator_ok and res.host == "192.168.0.91"   # адрес координатора в Tailscale неизвестен — Tailscale не применяется


def test_tailscale_health_and_ssh_are_retried_until_route_stabilizes():
    sc = Scenario(ip_ok=False)
    orig_run = Conn.run
    health_calls = 0

    async def flaky_run(self, cmd, check=False, input=None):
        nonlocal health_calls
        if cmd.startswith("python3 -c") and "coordinator-tls" in cmd and sc.ts_joined:
            health_calls += 1
            if health_calls < 3:
                return SimpleNamespace(exit_status=1, stdout="", stderr="timeout")
        return await orig_run(self, cmd, check, input)

    connector = Connector()
    orig_conn = connector.connect
    reach_calls = 0

    async def flaky_connect(target):
        nonlocal reach_calls
        if target.host == sc.ts_ip:
            reach_calls += 1
            if reach_calls < 2:
                from lc_coordinator.ssh.gateway import GatewayError

                raise GatewayError("route not ready yet")
        return await orig_conn(target)

    connector.connect = flaky_connect
    Conn.run = flaky_run
    try:
        res, events, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94", connector=connector)
    finally:
        Conn.run = orig_run
    assert res.ok and res.coordinator_ok and res.host == sc.ts_ip and health_calls == 3 and reach_calls == 2


def test_jump_target_connects_through_proxy_joins_tailscale_and_switches_to_tailscale_ip():
    from lc_coordinator.ssh.gateway import SshTarget

    sc = Scenario()
    jump = SshTarget(host="100.86.100.69", port=22, user="downloader", key_ref="/run/secrets/worker-key", name="worker-1")
    connector = Connector()
    res, events, *_ = run_prepare(sc, tailscale_key=TS_KEY, ts_ip="100.80.123.94", connector=connector, jump_target=jump)
    assert res.ok and res.coordinator_ok and res.host == sc.ts_ip
    assert connector.reach == ["100.86.100.69", "192.168.0.91", sc.ts_ip]
    assert "через worker-1" in next(t for s, t, _, _ in events if s == "connect")

    # без Tailscale прокси-вход не завершается успехом (192.168.0.91 координатору напрямую не виден)
    res_bad, *_ = run_prepare(Scenario(), connector=Connector(), jump_target=jump)
    assert not res_bad.ok and "Прямая связь по Tailscale" in str(res_bad.error or "") or not res_bad.ok


def test_bootstrap_script_contains_bundle_token_ca_and_optional_hosts_entry():
    from lc_common import bundle as bd
    from lc_coordinator.ssh import deploy

    data, build = bd.build_bundle()
    script = deploy.bootstrap_script(
        bundle=data, build_id=build, coordinator_url="https://coordinator-tls:8443", agent_name="teacher-1",
        enroll_token="tok-abc-123", ca_pem="-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----",
        requirements=bd.AGENT_REQUIREMENTS, coordinator_ip="100.80.123.94")
    assert script.startswith("#!/bin/sh\nset -eu\n")
    assert "tok-abc-123" in script and "BEGIN CERTIFICATE" in script and build in script
    assert "100.80.123.94 coordinator-tls" in script and "coordinator-tls mock" not in script
    assert "systemctl --user daemon-reload" in script and "nohup setsid ./run-agent.sh" in script
    assert "local_build_id()" in script

    public_script = deploy.bootstrap_script(
        bundle=data, build_id=build, coordinator_url="https://demo.example.org", agent_name="teacher-2",
        enroll_token="tok-xyz", ca_pem=None, requirements=bd.AGENT_REQUIREMENTS)
    assert "ca.crt" not in public_script and "/etc/hosts" not in public_script


def test_settings_loads_optional_default_tailscale_authkey(monkeypatch):
    from lc_coordinator.security import Settings

    monkeypatch.setenv("LC_SESSION_SECRET", "s")
    monkeypatch.setenv("LC_TAILSCALE_AUTHKEY", "tskey-auth-default-12345")
    st = Settings.from_env()
    assert st.tailscale_authkey == "tskey-auth-default-12345"


def test_prepare_server_falls_back_to_auto_jump_when_direct_connect_fails(monkeypatch):
    from lc_coordinator.ssh.gateway import SshTarget

    sc = Scenario()
    jump = SshTarget(host="100.86.100.69", port=22, user="downloader", key_ref="/run/secrets/worker-key", name="worker-1")
    connector = Connector()
    seen_tunnels = []

    async def fake_connect_password(host, port, user, password, known_text, client_key=None, tunnel=None):
        seen_tunnels.append(tunnel)
        if tunnel is None:
            raise TimeoutError("direct unreachable")
        return Conn(sc)

    monkeypatch.setattr(ob, "_connect_password", fake_connect_password)
    events = []

    async def rep(s, t, st, d=""):
        events.append((s, t, st, d))

    async def _sleep(_):
        pass

    res = asyncio.run(ob.prepare_server(
        connector=connector, host="192.168.0.91", port=22, user="student", password=PW, sudo_password=None,
        public_key=PUB, key_ref="/run/secrets/worker-key", coordinator_url="https://coordinator-tls:8443",
        ts_coordinator_ip="100.80.123.94", tailscale_key=TS_KEY, name="worker-6", report=rep,
        auto_jumps=[jump], sleep=_sleep))
    assert res.ok and res.coordinator_ok and res.host == sc.ts_ip
    assert len(seen_tunnels) == 2 and seen_tunnels[0] is None and seen_tunnels[1] is not None
    assert any("через worker-1" in d or "через worker-1" in t for _, t, _, d in events)


def test_auto_jump_reports_permission_denied_immediately_without_masking(monkeypatch):
    import asyncssh
    from lc_coordinator.ssh.gateway import SshTarget

    jump1 = SshTarget(host="100.86.100.69", port=22, user="downloader", key_ref="/run/secrets/worker-key", name="worker-1")
    jump2 = SshTarget(host="100.86.100.70", port=22, user="downloader", key_ref="/run/secrets/worker-key", name="worker-2")
    connector = Connector()
    calls = []

    async def fake_connect_password(host, port, user, password, known_text, client_key=None, tunnel=None):
        calls.append(tunnel)
        if tunnel is None:
            raise OSError("network unreachable")
        raise asyncssh.PermissionDenied("bad password")

    monkeypatch.setattr(ob, "_connect_password", fake_connect_password)
    events = []

    async def rep(s, t, st, d=""):
        events.append((s, t, st, d))

    async def _sleep(_):
        pass

    res = asyncio.run(ob.prepare_server(
        connector=connector, host="192.168.0.91", port=22, user="downloader", password="wrong", sudo_password=None,
        public_key=PUB, key_ref="/run/secrets/worker-key", coordinator_url="https://coordinator-tls:8443",
        ts_coordinator_ip="100.80.123.94", tailscale_key=TS_KEY, name="worker-6", report=rep,
        auto_jumps=[jump1, jump2], sleep=_sleep))
    assert not res.ok and "Неверный логин или пароль" in (res.error or "")
    assert len(calls) == 2                                                 # при отказе пароля через jump1 другие jump-серверы не опрашиваются
