"""Подключение нового сервера по логину и паролю: всё, что нужно сделать на сервере до установки агента.

Порядок: войти по паролю (отпечаток сервера принимается при первом подключении и показывается) → положить в
`authorized_keys` ключ координатора → дальше работать только по ключу → проверить Python 3.10+ и `venv` (при необходимости
доставить через `sudo apt-get`) → выбрать каталог для видео → убедиться, что сервер видит координатор, и прописать ему адрес
координатора (`/etc/hosts`); если сервер из другой сети, подключить его к Tailscale по ключу.

Пароль и ключ Tailscale живут только в памяти на время подключения: на диск, в базу, журналы и отчёт они не попадают
(пароль sudo передаётся серверу через stdin, а не в командной строке).
"""
from __future__ import annotations

import asyncio
import re
import shlex
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from urllib.parse import urlparse

import asyncssh

from lc_coordinator.ssh.deploy import check_reachable
from lc_coordinator.ssh.gateway import SshTarget

MIN_PY = (3, 10)
MIN_FREE_GB = 5
TS_IP = re.compile(r"^100\.\d{1,3}\.\d{1,3}\.\d{1,3}$")
IP_RE = re.compile(r"^[0-9a-fA-F:.]{3,45}$")
HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,255}$")

Report = Callable[[str, str, str, str], Awaitable[None]]       # (шаг, заголовок, статус ok|warn|fail|info, пояснение)

# одним запросом: кто мы, откуда пришли, есть ли Python/venv/sudo/curl/Tailscale, сколько места
PROBE = r"""
echo "home=$HOME"
echo "user=$(id -un)"
echo "uid=$(id -u)"
echo "ssh_conn=$SSH_CONNECTION"
py=$(command -v python3 2>/dev/null)
echo "python=$py"
if [ -n "$py" ]; then
  echo "pyver=$("$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
  if "$py" -c 'import venv, ensurepip' >/dev/null 2>&1; then echo venv=ok; else echo venv=missing; fi
fi
if sudo -n true 2>/dev/null; then echo sudo=nopasswd; elif command -v sudo >/dev/null 2>&1; then echo sudo=password; else echo sudo=none; fi
if command -v apt-get >/dev/null 2>&1; then echo pkg=apt; else echo pkg=other; fi
if command -v curl >/dev/null 2>&1; then echo curl=ok; else echo curl=missing; fi
if command -v tailscale >/dev/null 2>&1; then echo tailscale=yes; else echo tailscale=no; fi
if command -v docker >/dev/null 2>&1; then
  if docker info >/dev/null 2>&1; then echo docker=ok; else echo docker=perm; fi
else
  echo docker=no
fi
echo "os=$(. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME")"
echo "free_kb=$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2{print $4}')"
if [ -w /data/videos ]; then echo data_writable=yes; else echo data_writable=no; fi
"""

# установка Tailscale из apt-репозитория (сайт tailscale.com со скриптом install.sh у некоторых провайдеров недоступен)
TS_INSTALL = (
    ". /etc/os-release; base=https://pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME; "
    "curl -fsSL --max-time 60 $base.noarmor.gpg | tee /usr/share/keyrings/tailscale-archive-keyring.gpg >/dev/null && "
    "curl -fsSL --max-time 60 $base.tailscale-keyring.list | tee /etc/apt/sources.list.d/tailscale.list >/dev/null && "
    "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq && "
    "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y tailscale")


@dataclass
class Prepared:
    ok: bool
    host: str                                  # адрес, под которым сервер заносится в реестр
    storage_path: str = ""
    fingerprint: str = ""
    coordinator_ok: bool = False               # сервер видит координатор (агент сможет зарегистрироваться)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def parse_probe(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2).strip() for m in re.finditer(r"^(\w+)=(.*)$", text or "", flags=re.M)}


def py_ok(version: str | None) -> bool:
    try:
        a, b = (version or "").split(".")[:2]
        return (int(a), int(b)) >= MIN_PY
    except ValueError:
        return False


def known_spec(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


def known_line(host: str, port: int, key) -> str:
    """Строка known_hosts: `host ssh-ed25519 AAAA…` (комментарий ключа отбрасывается)."""
    pub = key.export_public_key().decode().strip().split()
    return f"{known_spec(host, port)} {pub[0]} {pub[1]}"


def has_entry(known_text: str, host: str, port: int) -> bool:
    spec = known_spec(host, port)
    for ln in (known_text or "").splitlines():
        parts = ln.split()
        if parts and not parts[0].startswith("#") and spec in parts[0].split(","):
            return True
    return False


def health_cmd(url: str, host_header: str | None = None) -> str:
    """Проверка с сервера, что координатор отвечает (сертификат по IP не проверяем: важна доступность)."""
    hdr = f",headers={{'Host':{host_header!r}}}" if host_header else ""
    code = ("import ssl,urllib.request as u;c=ssl.create_default_context();c.check_hostname=False;c.verify_mode=ssl.CERT_NONE;"
            f"r=u.urlopen(u.Request({url!r}{hdr}),timeout=6,context=c);b=r.read(256).decode('utf-8','ignore');"
            "print(r.status if '\"status\"' in b else 0)")
    return f"python3 -c {shlex.quote(code)}"


def hosts_cmd(ip: str, cname: str) -> str:
    return f"sed -i '/[[:space:]]{cname}\\([[:space:]]\\|$\\)/d' /etc/hosts; echo '{ip} {cname}' >> /etc/hosts"


async def _connect_password(host: str, port: int, user: str, password: str | None, known_text: str | None,
                            client_key=None, tunnel=None):
    """Первый вход: по паролю или по приватному ключу (client_key). Есть сохранённый отпечаток — он проверяется;
    нет — принимается (и показывается в отчёте)."""
    auth = ({"client_keys": [client_key], "password": None, "preferred_auth": ("publickey",)} if client_key is not None else
            {"client_keys": None, "password": password, "preferred_auth": ("password", "keyboard-interactive")})
    kw: dict = {"tunnel": tunnel} if tunnel is not None else {}
    return await asyncio.wait_for(asyncssh.connect(
        host=host, port=port, username=user, agent_path=None, known_hosts=asyncssh.import_known_hosts(known_text) if known_text else None,
        login_timeout=15, connect_timeout=15, **kw, **auth), timeout=20)


async def prepare_server(*, connector, host: str, port: int, user: str, password: str | None, sudo_password: str | None, public_key: str,
                         key_ref: str, coordinator_url: str, ts_coordinator_ip: str | None, tailscale_key: str | None, name: str,
                         report: Report, connect=None, login_key=None, jump_target: SshTarget | None = None,
                         auto_jumps: tuple[SshTarget, ...] | list[SshTarget] = (), sleep=None) -> Prepared:
    """Подготовить сервер к установке агента. Каждый шаг сообщается через `report`; при неустранимой проблеме ok=False.

    Первый вход — по паролю или (если передан login_key — загруженный пользователем приватный ключ) по ключу.
    Если задан `jump_target` (например, сервер дома, уже подключённый через Tailscale), вход идёт туннелем через него.
    Если `jump_target` не задан, а прямой вход не удался (сеть/таймаут), координатор пробует туннель через `auto_jumps`."""
    secrets = [x for x in (password, sudo_password, tailscale_key) if x]
    sudo_password = sudo_password or password or None   # у большинства пользователей пароль sudo = пароль входа
    how = "ключу" if login_key is not None else "паролю"
    pause = sleep or asyncio.sleep
    out = Prepared(ok=False, host=host)
    perm_msg = ("Сервер не принял приватный ключ (не тот ключ, логин или он не добавлен в authorized_keys)."
                if login_key is not None else "Неверный логин или пароль (либо вход по паролю на сервере отключён).")
    hostkey_msg = ("Отпечаток сервера не совпал с ранее сохранённым: возможна подмена. "
                   "Если сервер переустанавливали, удалите его старую запись из known_hosts.")

    def scrub(text: str) -> str:
        for sec in secrets:
            text = text.replace(sec, "***")
        return text

    async def say(step: str, title: str, status: str, detail: str = "") -> None:
        await report(step, title, status, scrub(detail))

    async def fail(step: str, title: str, detail: str) -> Prepared:
        out.error = scrub(detail)
        await say(step, title, "fail", detail)
        return out

    conn = None
    jump_conn = None
    try:
        # 0. при необходимости: вход через уже подключённый сервер в той же сети (SSH-туннель)
        if jump_target is not None:
            try:
                jump_conn = await asyncio.wait_for(connector.connect(jump_target), timeout=20)
            except Exception as e:  # noqa: BLE001
                return await fail("connect", f"Прокси-сервер {jump_target.name}",
                                  f"Не удалось подключиться к прокси-серверу {jump_target.name} ({jump_target.host}): "
                                  f"{e if e.__class__.__name__ == 'GatewayError' else type(e).__name__}.")

        # 1. вход по паролю/ключу (+ первичное доверие отпечатку сервера); при недоступности напрямую — автоподбор прокси
        known = connector.known_text() if hasattr(connector, "known_text") else ""
        seen = has_entry(known, host, port)
        title = f"Вход по {how}" + (f" (через {jump_target.name})" if jump_target is not None else "")
        try:
            if connect is not None:
                conn = await connect(host, port, user, password, known if seen else None, login_key)
            else:
                conn = await _connect_password(host, port, user, password, known if seen else None, login_key, tunnel=jump_conn)
        except asyncssh.PermissionDenied:
            return await fail("connect", title, perm_msg)
        except asyncssh.HostKeyNotVerifiable:
            return await fail("connect", title, hostkey_msg)
        except (OSError, asyncio.TimeoutError, asyncssh.Error) as direct_err:
            candidates = [jt for jt in (auto_jumps or ()) if jt.host != host and jt.host != "self-enrolled"][:5]
            if jump_target is not None or connect is not None or not candidates:
                return await fail("connect", title, f"Не удалось подключиться к {host}:{port} ({type(direct_err).__name__}). "
                                  "Проверьте адрес, порт и что сервер доступен с этого компьютера (сеть, VPN).")
            for jt in candidates:
                await say("connect", title, "info",
                          f"Напрямую к {host}:{port} не подключиться ({type(direct_err).__name__}) — пробую через {jt.name} ({jt.host})…")
                jconn = None
                jt_title = f"Вход по {how} (через {jt.name})"
                try:
                    jconn = await asyncio.wait_for(connector.connect(jt), timeout=10)
                    c2 = await _connect_password(host, port, user, password, known if seen else None, login_key, tunnel=jconn)
                    jump_conn, jump_target, conn, title, jconn = jconn, jt, c2, jt_title, None
                    break
                except asyncssh.PermissionDenied:
                    return await fail("connect", jt_title, perm_msg)
                except asyncssh.HostKeyNotVerifiable:
                    return await fail("connect", jt_title, hostkey_msg)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    if jconn is not None:
                        jconn.close()
            if conn is None:
                tried = ", ".join(jt.name for jt in candidates)
                return await fail("connect", title,
                                  f"Не удалось подключиться к {host}:{port} ({type(direct_err).__name__}; также проверены: {tried}). "
                                  "Проверьте адрес, порт и что сервер доступен (сеть, VPN) — или используйте команду самоподключения.")
        hostkey = conn.get_server_host_key()
        out.fingerprint = hostkey.get_fingerprint() if hostkey else ""
        await say("connect", title, "ok", f"Вошли как {user}@{host}. Отпечаток сервера: {out.fingerprint}"
                  + ("" if seen else " (принят при первом подключении)"))
        if not seen and hostkey is not None:
            if not (hasattr(connector, "add_known_host") and connector.add_known_host(known_line(host, port, hostkey))):
                return await fail("trust", "Доверие отпечатку", "Некуда сохранить отпечаток сервера (не настроен LC_SSH_KNOWN_HOSTS_EXTRA). "
                                  f"Добавьте вручную: ssh-keyscan -t ed25519 {host} >> secrets/known_hosts")

        # 2. ключ координатора в authorized_keys → дальше без пароля
        key = shlex.quote(public_key.strip())
        r = await conn.run("mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
                           f"(grep -qxF {key} ~/.ssh/authorized_keys || "
                           f"{{ [ ! -s ~/.ssh/authorized_keys ] || [ -z \"$(tail -c1 ~/.ssh/authorized_keys)\" ] || echo >> ~/.ssh/authorized_keys; "
                           f"echo {key} >> ~/.ssh/authorized_keys; }})", check=False)
        if r.exit_status != 0:
            return await fail("key", "Ключ координатора", "Не удалось записать ~/.ssh/authorized_keys (нет прав на домашний каталог?).")
        if jump_conn is not None and connect is None and hasattr(connector, "secrets"):
            # напрямую до {host} из другой сети хода нет — проверяем вход по ключу тем же туннелем
            try:
                ck = asyncssh.import_private_key(connector.secrets.get(key_ref).reveal())
                c_key = await _connect_password(host, port, user, None, connector.known_text(), client_key=ck, tunnel=jump_conn)
                try:
                    rk = await asyncio.wait_for(c_key.run("echo ok", check=False), timeout=10)
                    if (rk.stdout or "").strip() != "ok":
                        return await fail("key", "Ключ координатора", "Ключ записан, но вход по ключу вернул неожиданный ответ.")
                finally:
                    c_key.close()
            except Exception as e:  # noqa: BLE001
                return await fail("key", "Ключ координатора", f"Ключ записан, но вход по ключу через {jump_target.name} не прошёл ({type(e).__name__}).")
        else:
            target = SshTarget(host=host, port=port, user=user, key_ref=key_ref, name=name)
            reach = await check_reachable(connector, target, timeout=15)
            if not reach.ok:
                return await fail("key", "Ключ координатора", f"Ключ записан, но вход по ключу не прошёл: {reach.error}")
        await say("key", "Ключ координатора", "ok", "Ключ добавлен в authorized_keys, вход по ключу работает — "
                  + ("ваш приватный ключ больше не нужен." if login_key is not None else "пароль больше не нужен."))

        # 3. что за сервер
        r = await conn.run(f"sh -c {shlex.quote(PROBE)}", check=False)
        info = parse_probe(r.stdout or "")
        home, sudo_mode = info.get("home") or f"/home/{user}", info.get("sudo", "none")
        is_root = info.get("uid") == "0"                                   # под root sudo не нужен: все права есть
        free_gb = int(info["free_kb"]) / 1024 / 1024 if (info.get("free_kb") or "").isdigit() else None
        await say("probe", "Проверка сервера", "ok", f"{info.get('os') or 'Linux'}; Python {info.get('pyver') or 'не найден'}; "
                  f"права: {'root' if is_root else 'sudo ' + sudo_mode}; свободно {free_gb:.0f} ГБ" if free_gb is not None else f"{info.get('os') or 'Linux'}")
        if free_gb is not None and free_gb < MIN_FREE_GB:
            out.warnings.append(f"Мало места на диске: {free_gb:.1f} ГБ.")
            await say("space", "Место на диске", "warn", f"Свободно {free_gb:.1f} ГБ (рекомендуется от {MIN_FREE_GB} ГБ).")

        async def sudo(cmd: str, timeout: float = 600):
            """Команда от root: напрямую (если вошли как root), через sudo без пароля или с паролем через stdin. None — недоступно."""
            if is_root:
                return await asyncio.wait_for(conn.run(f"sh -c {shlex.quote(cmd)}", check=False), timeout)
            if sudo_mode == "nopasswd":
                return await asyncio.wait_for(conn.run(f"sudo -n sh -c {shlex.quote(cmd)}", check=False), timeout)
            if sudo_mode == "password" and sudo_password:
                return await asyncio.wait_for(conn.run(f"sudo -S -p '' sh -c {shlex.quote(cmd)}", input=sudo_password + "\n", check=False), timeout)
            return None

        sudo_ok = is_root
        if not is_root and sudo_mode in ("nopasswd", "password"):
            t = await sudo("true", 30)
            sudo_ok = bool(t and t.exit_status == 0)
            if sudo_ok:
                # на свежем сервере без linger systemd --user убивает агента сразу после закрытия SSH-сессии
                await sudo(f"loginctl enable-linger {shlex.quote(info.get('user') or user)} 2>/dev/null || true", 30)
            else:
                no_pw = sudo_mode == "password" and not sudo_password
                out.warnings.append("sudo требует пароль, а он не указан." if no_pw else "Пароль sudo не подошёл: действия, требующие root, пропущены.")
                await say("sudo", "Права sudo", "warn", "sudo требует пароль, а вход был по ключу: укажите пароль sudo в «Дополнительно»." if no_pw else
                          "Пароль sudo не подошёл (укажите его отдельно, если он отличается от пароля входа).")

        # 4. Python 3.10+ с venv
        need_py = not py_ok(info.get("pyver")) or info.get("venv") != "ok"
        if need_py:
            if sudo_ok and info.get("pkg") == "apt":
                await say("python", "Python и venv", "info", "Ставлю python3, python3-venv, python3-pip (apt)…")
                r = await sudo("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq; "
                               "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y python3 python3-venv python3-pip")
                r2 = await conn.run(f"sh -c {shlex.quote(PROBE)}", check=False)
                info = parse_probe(r2.stdout or "")
            if not py_ok(info.get("pyver")) or info.get("venv") != "ok":
                return await fail("python", "Python и venv", f"Нужен Python {MIN_PY[0]}.{MIN_PY[1]}+ с модулем venv (сейчас: "
                                  f"{info.get('pyver') or 'не найден'}, venv: {info.get('venv', 'нет')}). Установите: sudo apt install python3 python3-venv")
        await say("python", "Python и venv", "ok", f"Python {info.get('pyver')}, venv есть.")

        # 4а. Docker для запуска контейнера агента на удалённом сервере через Ansible
        if info.get("docker") in ("no", "perm"):
            if sudo_ok and info.get("docker") == "no" and info.get("pkg") == "apt":
                await say("docker", "Docker на сервере", "info", "Ставлю Docker для контейнера агента (apt)…")
                await sudo("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq && "
                           "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y docker.io ca-certificates && "
                           "(systemctl enable --now docker >/dev/null 2>&1 || service docker start >/dev/null 2>&1 || true)")
            if sudo_ok and not is_root:
                await sudo(f"usermod -aG docker {shlex.quote(info.get('user') or user)} 2>/dev/null || true", 30)
            await say("docker", "Docker на сервере", "ok" if sudo_ok else "warn",
                      "Docker подготовлен для развёртывания контейнера агента через Ansible." if sudo_ok
                      else "Docker не настроен и нет прав sudo: для контейнера агента может потребоваться Docker.")

        # 5. каталог для видео
        out.storage_path = "/data/videos" if info.get("data_writable") == "yes" else f"{home.rstrip('/')}/videos"
        await say("storage", "Каталог для видео", "ok", out.storage_path)

        # 6. связь сервера с координатором
        cu = urlparse(coordinator_url)
        scheme = cu.scheme or "https"
        cname, cport = cu.hostname or "coordinator-tls", cu.port or (443 if scheme == "https" else 80)
        cip = (info.get("ssh_conn") or "").split()[0] if info.get("ssh_conn") else ""
        if cip.startswith("::ffff:"):
            cip = cip[7:]
        cip = cip if IP_RE.match(cip or "") else ""

        async def health(target_host: str, host_header: str | None = None) -> bool:
            th = f"[{target_host}]" if ":" in target_host and not target_host.startswith("[") else target_host
            h = await conn.run(health_cmd(f"{scheme}://{th}:{cport}/api/health", host_header=host_header), check=False)
            return h.exit_status == 0 and (h.stdout or "").strip() == "200"

        async def set_hosts(ip: str) -> bool:
            if not (sudo_ok and IP_RE.match(ip) and HOST_RE.match(cname)):
                return False
            h = await sudo(hosts_cmd(ip, cname), 60)
            return bool(h and h.exit_status == 0)

        ts_ok = bool(ts_coordinator_ip and TS_IP.match(ts_coordinator_ip))
        # ключ Tailscale введён — значит, агент должен работать из любой сети: тогда всегда через Tailscale, даже если сервер
        # и так видит координатор по локальной сети (иначе при смене сети ноутбука такой сервер «отвалится»)
        want_ts = bool(tailscale_key and ts_ok)

        async def via_lan() -> bool:
            """Сервер видит координатор по обычной (локальной) сети. True — этот путь сработал или подсказан, Tailscale не нужен."""
            if await health(cname):
                out.coordinator_ok = True
                await say("coordinator", "Связь с координатором", "ok", f"Сервер уже видит {cname}:{cport}.")
                return True
            if cip and await health(cip, host_header=cname):
                if await set_hosts(cip) and await health(cname):
                    out.coordinator_ok = True
                    await say("coordinator", "Связь с координатором", "ok", f"Сервер видит координатор по адресу {cip}:{cport}; имя {cname} прописано в /etc/hosts.")
                else:
                    out.warnings.append(f"Не удалось прописать имя {cname} в /etc/hosts (нужен sudo).")
                    await say("coordinator", "Связь с координатором", "warn", f"Координатор доступен по {cip}:{cport}, но имя {cname} прописать не удалось "
                              f"(нужен sudo). Выполните на сервере: echo '{cip} {cname}' | sudo tee -a /etc/hosts")
                return True
            return False

        handled = False if (want_ts or jump_target is not None) else await via_lan()
        if not handled:
            # сервер из другой сети (или нужен доступ из любой сети): единственный надёжный путь — Tailscale
            async def join_ts(reset: bool = False) -> str:
                extra = " --reset" if reset else ""
                up = await sudo(
                    f"(systemctl enable --now tailscaled >/dev/null 2>&1 || true); "
                    f"tailscale up --authkey={shlex.quote(tailscale_key)} --hostname={shlex.quote(name)} --accept-dns=false{extra}",
                    180,
                )
                if not up or up.exit_status != 0:
                    out.warnings.append("Не удалось подключить сервер к Tailscale (ключ просрочен или неверен?).")
                    await say("tailscale", "Tailscale", "warn", "tailscale up не удался: проверьте ключ (Reusable, не просрочен).")
                    return ""
                tr = await conn.run("tailscale ip -4 2>/dev/null | head -1", check=False)
                return (tr.stdout or "").strip()

            async def wait_health_cname() -> bool:
                for attempt in range(5):
                    if await health(cname):
                        return True
                    if attempt < 4:
                        await pause(3.0)
                return False

            ts_server_ip = ""
            if info.get("tailscale") == "yes":
                tr = await conn.run("tailscale ip -4 2>/dev/null | head -1", check=False)
                ts_server_ip = (tr.stdout or "").strip()
            if not ts_ok:
                out.warnings.append("Сервер не видит координатор, а адрес координатора в Tailscale не задан (LC_COORDINATOR_TS_IP).")
                await say("coordinator", "Связь с координатором", "warn", f"Сервер не достучался до {cip or 'координатора'}:{cport}. Он, вероятно, в другой сети. "
                          "Нужен Tailscale: укажите адрес координатора в Tailscale (100.x) в форме или задайте LC_COORDINATOR_TS_IP.")
            elif not TS_IP.match(ts_server_ip):
                if not tailscale_key:
                    out.warnings.append("Сервер в другой сети: для связи нужен ключ Tailscale.")
                    await say("coordinator", "Связь с координатором", "warn", "Сервер не видит координатор (другая сеть). Введите ключ Tailscale в форме — "
                              "подключу сервер к вашей сети Tailscale автоматически.")
                elif not sudo_ok or info.get("pkg") != "apt":
                    out.warnings.append("Tailscale автоматически можно поставить только на Debian/Ubuntu с работающим sudo.")
                    await say("tailscale", "Tailscale", "warn", "Автоустановка Tailscale возможна только на Debian/Ubuntu с работающим sudo; поставьте вручную: "
                              "https://tailscale.com/download/linux")
                else:
                    await say("tailscale", "Tailscale", "info", "Подключаю сервер к вашей сети Tailscale, чтобы он работал из любой сети "
                              "(если Tailscale не установлен, ставлю: до 2–3 минут)…")
                    if info.get("tailscale") != "yes":
                        if info.get("curl") != "ok":
                            await sudo("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 update -qq; "
                                       "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120 install -y curl", 300)
                        ti = await sudo(TS_INSTALL, 600)
                        if not ti or ti.exit_status != 0:
                            out.warnings.append("Не удалось установить Tailscale.")
                    ts_server_ip = await join_ts()
            if ts_ok and TS_IP.match(ts_server_ip):
                hosts_ok = await set_hosts(ts_coordinator_ip)
                reachable_coord = hosts_ok and await wait_health_cname()
                if not reachable_coord and hosts_ok and tailscale_key and sudo_ok and info.get("tailscale") == "yes":
                    # возможно, сервер был в старой/чужой сети Tailscale — переподключаем новым ключом
                    new_ip = await join_ts(reset=True)
                    if TS_IP.match(new_ip):
                        ts_server_ip = new_ip
                        reachable_coord = await wait_health_cname()
                if reachable_coord:
                    out.coordinator_ok = True
                    await say("tailscale", "Tailscale", "ok", f"Сервер в сети Tailscale ({ts_server_ip}) и видит координатор {ts_coordinator_ip}:{cport}.")
                    # дальше координатор может ходить к серверу по Tailscale — это работает из любой сети
                    if hostkey is not None and hasattr(connector, "add_known_host") and connector.add_known_host(known_line(ts_server_ip, port, hostkey)):
                        tr2 = None
                        for attempt in range(4):
                            tr2 = await check_reachable(connector, SshTarget(host=ts_server_ip, port=port, user=user, key_ref=key_ref, name=name), timeout=15)
                            if tr2.ok:
                                break
                            if attempt < 3:
                                await pause(3.0)
                        if tr2 and tr2.ok:
                            out.host = ts_server_ip
                            await say("address", "Адрес сервера", "ok", f"Сервер будет подключён по адресу Tailscale {ts_server_ip} (работает из любой сети).")
                else:
                    out.warnings.append("Сервер в Tailscale, но координатор не отвечает: проверьте, что порт координатора открыт на ноутбуке.")
                    await say("tailscale", "Tailscale", "warn", f"Сервер в Tailscale ({ts_server_ip}), но {ts_coordinator_ip}:{cport} не отвечает. Проверьте "
                              "брандмауэр Windows (порт 8443, профиль «Любой/Any») и что в AmneziaVPN исключена подсеть 100.64.0.0/10.")
            if jump_target is not None and (not out.coordinator_ok or not TS_IP.match(out.host)):
                return await fail("tailscale", "Прямая связь по Tailscale",
                                  f"Через {jump_target.name} мы вошли, но координатор не смог дотянуться до нового сервера напрямую по Tailscale. "
                                  "Проверьте ключ Tailscale, адрес координатора (100.x) и правило брандмауэра на порт 8443.")
            if want_ts and jump_target is None and not out.coordinator_ok:   # Tailscale не получился — хотя бы локальная сеть, чтобы агент работал дома
                await via_lan()
        out.ok = True
        return out
    except Exception as e:  # noqa: BLE001 — любая неожиданная ошибка не должна оставить подключение «висеть»
        return await fail("error", "Подготовка сервера", f"Непредвиденная ошибка: {type(e).__name__}")
    finally:
        if conn is not None:
            conn.close()
        if jump_conn is not None:
            jump_conn.close()
