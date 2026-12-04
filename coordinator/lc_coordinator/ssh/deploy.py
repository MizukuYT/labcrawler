"""Проверка доступности и установка/обновление агента на сервере по SSH (раздел 5.1).

Установка использует тот же пакет `lc_agent` + `lc_common` (tar.gz), что и самообновление агентов; сторонние зависимости
(httpx, psutil, pydantic) ставятся в отдельный virtualenv на сервере. Раскладка в домашнем каталоге пользователя:

    lc-agent/venv/                 virtualenv с зависимостями
    lc-agent/app/<сборка>/…        код агента (неизменяемый), lc-agent/app/current -> <сборка>
    lc-agent/state/                состояние агента (токен, журнал, обновления)
    lc-agent/run-agent.sh          запуск агента (используют и systemd, и запасной запуск через nohup)
    lc-agent/enroll.token, ca.crt  токен регистрации (0600) и сертификат УЦ координатора

Все значения, подставляемые в команды и сценарий запуска, экранируются (shlex.quote). Токен регистрации передаётся только
файлом через SFTP с правами 0600 и никогда не попадает в командные строки, журналы и ответы API.
"""
from __future__ import annotations

import asyncio
import base64
import os
import re
import shlex
import time
from dataclasses import dataclass, field, replace
from urllib.parse import urlparse

from lc_common.logging import get_logger
from lc_coordinator.ssh.gateway import GatewayError, SshTarget

log = get_logger(component="deploy")

UNIT = """[Unit]
Description=LabCrawler agent
After=network-online.target

[Service]
ExecStart=%h/{base}/run-agent.sh
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
"""


def run_script(base: str, url: str, name: str, storage: str, has_token: bool, has_ca: bool) -> str:
    """Сценарий запуска агента с простым надзором (нужен там, где нет systemd, и для отката неудачного обновления).

    Агент — дочерний процесс; самообновление заменяет его на месте (execve), PID не меняется. Код возврата 0 (штатная
    остановка) завершает сценарий, любой другой — перезапуск через 3 с. PID сценария пишется в agent.pid: остановка —
    `kill $(cat agent.pid)`, сигнал передаётся агенту."""
    q = shlex.quote
    args = [f"--coordinator {q(url)}", f"--name {q(name)}", f'--state-dir "$HOME/{base}/state"', f"--storage {q(storage)}"]
    if has_token:
        args.append(f'--enroll-token-file "$HOME/{base}/enroll.token"')
    if has_ca:
        args.append(f'--ca-file "$HOME/{base}/ca.crt"')
    lines = [
        "#!/bin/sh",
        "set -u",
        f'cd "$HOME/{base}"',
        f'echo $$ > "$HOME/{base}/agent.pid"',
        f'export PYTHONPATH="$HOME/{base}/app/current"',
        "child=",
        "trap 'kill \"$child\" 2>/dev/null; exit 0' TERM INT",
        "while true; do",
        f'  "$HOME/{base}/venv/bin/python" -m lc_agent ' + " ".join(args) + " &",
        "  child=$!",
        '  wait "$child"',
        "  rc=$?",
        '  [ "$rc" -eq 0 ] && exit 0',
        "  sleep 3",
        "done",
    ]
    return "\n".join(lines) + "\n"


@dataclass
class ReachResult:
    ok: bool
    error: str | None = None
    latency_ms: float | None = None


@dataclass
class DeployResult:
    ok: bool
    steps: list[dict] = field(default_factory=list)
    error: str | None = None
    build_id: str | None = None
    mode: str | None = None


async def check_reachable(connector, target: SshTarget, timeout: float = 5.0) -> ReachResult:
    t0 = time.monotonic()
    try:
        conn = await asyncio.wait_for(connector.connect(target), timeout=timeout)
    except GatewayError as e:
        return ReachResult(False, str(e))
    except asyncio.TimeoutError:
        return ReachResult(False, "тайм-аут подключения")
    try:
        r = await asyncio.wait_for(conn.run("echo ok", check=False), timeout=timeout)
        ok = (r.stdout or "").strip() == "ok"
        return ReachResult(ok, None if ok else "неожиданный ответ сервера", (time.monotonic() - t0) * 1000)
    except Exception as e:  # noqa: BLE001
        return ReachResult(False, f"ошибка команды: {type(e).__name__}")
    finally:
        conn.close()


async def _put_bytes(sftp, path: str, data: bytes | str, mode: int | None = None) -> None:
    async with sftp.open(path, "wb" if isinstance(data, bytes) else "w") as f:
        await f.write(data)
    if mode is not None:
        await sftp.chmod(path, mode)


async def install_or_update_agent(connector, target: SshTarget, *, bundle: bytes, build_id: str, coordinator_url: str,
                                  agent_name: str, storage_path: str, enroll_token: str | None,
                                  ca_pem: str | None = None, requirements: tuple[str, ...] = (),
                                  remote_dir: str = "lc-agent", python: str = "python3",
                                  pip_args: list[str] | None = None) -> DeployResult:
    """Загрузить пакет агента, развернуть (через Ansible или venv/systemd) и запустить агента."""
    from lc_coordinator.ssh.ansible_deploy import ansible_available, deploy_via_ansible
    from lc_coordinator.ssh.gateway import AsyncsshConnector

    if os.environ.get("LC_AGENT_DEPLOY_MODE", "ansible") != "ssh_venv" and isinstance(connector, AsyncsshConnector) and ansible_available():
        effective = target
        if target.fallback_hosts:
            try:
                conn, used_host = await connector.connect_with_host(target)
                conn.close()
                if used_host != target.host:
                    effective = replace(target, host=used_host, fallback_hosts=())
            except GatewayError as e:
                return DeployResult(ok=False, build_id=build_id, error=str(e))
        return await deploy_via_ansible(
            connector, effective, bundle=bundle, build_id=build_id, coordinator_url=coordinator_url,
            agent_name=agent_name, storage_path=storage_path, enroll_token=enroll_token,
            ca_pem=ca_pem, requirements=requirements)

    res = DeployResult(ok=False, build_id=build_id)
    q = shlex.quote
    base = remote_dir
    try:
        conn = await connector.connect(target)
    except GatewayError as e:
        res.error = str(e)
        return res

    async def run(step: str, cmd: str, check: bool = True) -> str:
        r = await conn.run(cmd, check=False)
        ok = (r.exit_status == 0)
        res.steps.append({"step": step, "ok": ok, "exit": r.exit_status})
        if check and not ok:
            tail = (getattr(r, "stderr", "") or "").strip().splitlines()[-1:] or [""]
            raise RuntimeError(f"{step}: код {r.exit_status} {tail[0][:120]}".strip())
        return r.stdout or ""

    try:
        await run("mkdir", f"mkdir -p {q(base)}/state {q(base)}/app {q(storage_path)} ~/.config/systemd/user")
        if enroll_token:
            # выдан токен регистрации = сервер регистрируется заново (например, база координатора пересоздана): прежняя
            # регистрация агента (токен и ключ подписи из старой базы) недействительна и не должна подхватываться
            await run("reset_registration", f"rm -f {q(base)}/state/state.json")
        async with conn.start_sftp_client() as sftp:
            await _put_bytes(sftp, f"{base}/app/bundle-{build_id}.tar.gz", bundle)
            if enroll_token:
                await _put_bytes(sftp, f"{base}/enroll.token", enroll_token, 0o600)
            if ca_pem:
                await _put_bytes(sftp, f"{base}/ca.crt", ca_pem, 0o644)
            await _put_bytes(sftp, f"{base}/run-agent.sh",
                             run_script(base, coordinator_url, agent_name, storage_path, bool(enroll_token), bool(ca_pem)), 0o700)
            await _put_bytes(sftp, ".config/systemd/user/lc-agent.service", UNIT.format(base=base))
        res.steps.append({"step": "upload", "ok": True, "bytes": len(bundle)})

        await run("venv", f"test -x {q(base)}/venv/bin/python || {q(python)} -m venv {q(base)}/venv")
        reqs = " ".join(q(r) for r in (requirements or ()))
        pip = " ".join(q(a) for a in (pip_args or []))
        # зависимости ставятся только если чего-то не хватает: повторное обновление агента не ходит в интернет
        probe = f"{q(base)}/venv/bin/python -c 'import httpx, psutil, pydantic" + (", boto3" if "boto3" in reqs else "") + "'"
        await run("deps", f"{probe} 2>/dev/null || {q(base)}/venv/bin/pip install --quiet --disable-pip-version-check {pip} {reqs}")

        new = f"{base}/app/{build_id}"
        await run("extract", f"rm -rf {q(new)} && mkdir -p {q(new)} && tar xzf {q(base)}/app/bundle-{build_id}.tar.gz -C {q(new)} "
                             f"&& ln -sfn {q(build_id)} {q(base)}/app/current")
        # проверка: установленный код действительно соответствует заявленной сборке
        got = (await run("verify", f"PYTHONPATH={q(new)} {q(base)}/venv/bin/python -c "
                                   "'from lc_common import bundle; print(bundle.local_build_id())'")).strip()
        if got != build_id:
            raise RuntimeError(f"verify: сборка на сервере {got!r} не совпала с {build_id!r}")

        await run("linger", "loginctl enable-linger \"$(id -un)\" 2>/dev/null || true", check=False)
        rc = await conn.run("systemctl --user daemon-reload && systemctl --user enable lc-agent && "
                            "systemctl --user restart lc-agent", check=False)
        if rc.exit_status == 0:
            res.mode = "systemd"
        else:      # нет systemd --user (контейнер, минимальный сервер): запасной запуск
            res.mode = "nohup"
            await run("stop-old", f'if [ -f {q(base)}/agent.pid ]; then kill "$(cat {q(base)}/agent.pid)" 2>/dev/null || true; '
                                  f"sleep 1; fi", check=False)
            await run("start", f"cd {q(base)} && (nohup setsid ./run-agent.sh > agent.log 2>&1 < /dev/null &) ; sleep 2; "
                               f'kill -0 "$(cat agent.pid)"')
        res.steps.append({"step": "restart", "ok": True, "mode": res.mode})
        res.ok = True
    except Exception as e:  # noqa: BLE001
        res.error = f"{type(e).__name__}: {e}"[:300]
    finally:
        conn.close()
    return res


_IP_OK = re.compile(r"^[0-9a-fA-F:.]{3,45}$")
_HOST_OK = re.compile(r"^[A-Za-z0-9._-]{1,255}$")


def bootstrap_script(*, bundle: bytes, build_id: str, coordinator_url: str, agent_name: str, enroll_token: str,
                     ca_pem: str | None = None, requirements: tuple[str, ...] = (),
                     remote_dir: str = "lc-agent", storage_path: str = "",
                     coordinator_ip: str | None = None) -> str:
    """Сценарий самостоятельной установки агента на удалённом сервере (без входящего SSH).

    Сервер сам скачивает этот скрипт по одноразовому токену регистрации: ставит venv + зависимости, раскладывает
    пакет агента из встроенного base64-архива, кладёт enroll.token и ca.crt и запускает lc-agent через systemd --user
    или nohup. Если передан coordinator_ip (например, адрес ноутбука в Tailscale), прописывает имя хоста в /etc/hosts."""
    q = shlex.quote
    base = remote_dir
    b64 = base64.b64encode(bundle).decode("ascii")
    reqs = " ".join(q(r) for r in (requirements or ()))
    cu = urlparse(coordinator_url)
    cname = cu.hostname or ""
    hosts_block = ""
    if coordinator_ip and _IP_OK.match(coordinator_ip) and cname and _HOST_OK.match(cname):
        hosts_cmd = f"sed -i '/[[:space:]]{cname}\\([[:space:]]\\|$\\)/d' /etc/hosts; echo '{coordinator_ip} {cname}' >> /etc/hosts"
        hosts_block = (
            f"if [ \"$(id -u)\" -eq 0 ]; then sh -c {q(hosts_cmd)}; "
            f"elif command -v sudo >/dev/null 2>&1; then sudo sh -c {q(hosts_cmd)}; "
            f"else echo 'Предупреждение: добавьте в /etc/hosts: {coordinator_ip} {cname}' >&2; fi"
        )
    storage_expr = f"STORAGE={q(storage_path)}" if storage_path else 'if [ -w /data/videos ]; then STORAGE=/data/videos; else STORAGE="$HOME/videos"; fi'
    # run_script экранирует storage через shlex.quote, поэтому для динамического пути подставим реальное значение на сервере через __LC_STORAGE__
    run_sh_tpl = run_script(base, coordinator_url, agent_name, "__LC_STORAGE__", True, bool(ca_pem))
    lines = [
        "#!/bin/sh",
        "set -eu",
        hosts_block,
        'PY=$(command -v python3 || true)',
        'if [ -z "$PY" ] || ! "$PY" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null '
        '|| ! "$PY" -c "import venv, ensurepip" >/dev/null 2>&1; then',
        '  if command -v apt-get >/dev/null 2>&1; then',
        '    APT="DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120"',
        '    if [ "$(id -u)" -eq 0 ]; then $APT update -qq && $APT install -y python3 python3-venv python3-pip; '
        'else sudo $APT update -qq && sudo $APT install -y python3 python3-venv python3-pip; fi',
        '  else echo "Нужен Python 3.10+ с модулем venv" >&2; exit 1; fi',
        'fi',
        'if [ "$(id -u)" -ne 0 ] && command -v loginctl >/dev/null 2>&1; then',
        '  (loginctl enable-linger "$(id -un)" || sudo -n loginctl enable-linger "$(id -un)" || sudo loginctl enable-linger "$(id -un)" || true) 2>/dev/null || true',
        'fi',
        storage_expr,
        f'mkdir -p "$HOME/{base}/state" "$HOME/{base}/app" "$STORAGE" "$HOME/.config/systemd/user"',
        f'rm -f "$HOME/{base}/state/state.json"',
        f"cat > \"$HOME/{base}/enroll.token\" <<'__LC_EOF__'\n{enroll_token}\n__LC_EOF__",
        f'chmod 600 "$HOME/{base}/enroll.token"',
    ]
    if ca_pem:
        lines += [
            f"cat > \"$HOME/{base}/ca.crt\" <<'__LC_EOF__'\n{ca_pem.strip()}\n__LC_EOF__",
            f'chmod 644 "$HOME/{base}/ca.crt"',
        ]
    lines += [
        f"cat > \"$HOME/{base}/run-agent.sh\" <<'__LC_EOF__'\n{run_sh_tpl.rstrip()}\n__LC_EOF__",
        f'LC_S="$STORAGE" python3 -c "import os,pathlib,shlex; p=pathlib.Path(os.environ[\'HOME\'])/{base!r}/\'run-agent.sh\'; '
        f'p.write_text(p.read_text().replace(shlex.quote(\'__LC_STORAGE__\'), shlex.quote(os.environ[\'LC_S\'])))"',
        f'chmod 700 "$HOME/{base}/run-agent.sh"',
        f"cat > \"$HOME/.config/systemd/user/lc-agent.service\" <<'__LC_EOF__'\n{UNIT.format(base=base).rstrip()}\n__LC_EOF__",
        f'cat <<\'__LC_B64__\' | python3 -c "import base64,sys; sys.stdout.buffer.write(base64.b64decode(sys.stdin.read()))" '
        f'> "$HOME/{base}/app/bundle-{build_id}.tar.gz"\n{b64}\n__LC_B64__',
        f'test -x "$HOME/{base}/venv/bin/python" || python3 -m venv "$HOME/{base}/venv"',
        f'"$HOME/{base}/venv/bin/python" -c "import httpx, psutil, pydantic" 2>/dev/null '
        f'|| "$HOME/{base}/venv/bin/pip" install --quiet --disable-pip-version-check {reqs}',
        f'rm -rf "$HOME/{base}/app/{build_id}" && mkdir -p "$HOME/{base}/app/{build_id}" '
        f'&& tar xzf "$HOME/{base}/app/bundle-{build_id}.tar.gz" -C "$HOME/{base}/app/{build_id}" '
        f'&& ln -sfn {q(build_id)} "$HOME/{base}/app/current"',
        f'GOT=$(PYTHONPATH="$HOME/{base}/app/{build_id}" "$HOME/{base}/venv/bin/python" -c '
        f'"from lc_common import bundle; print(bundle.local_build_id())")',
        f'test "$GOT" = {q(build_id)}',
        'if systemctl --user daemon-reload >/dev/null 2>&1 && systemctl --user enable lc-agent >/dev/null 2>&1 '
        '&& systemctl --user restart lc-agent >/dev/null 2>&1; then',
        '  MODE=systemd',
        'else',
        '  MODE=nohup',
        f'  if [ -f "$HOME/{base}/agent.pid" ]; then kill "$(cat "$HOME/{base}/agent.pid")" 2>/dev/null || true; sleep 1; fi',
        f'  cd "$HOME/{base}" && (nohup setsid ./run-agent.sh > agent.log 2>&1 < /dev/null &) ; sleep 2; kill -0 "$(cat agent.pid)"',
        'fi',
        f'echo {q(f"Агент {agent_name} установлен и запущен (сборка {build_id}).")} "($MODE)"',
    ]
    return "\n".join(x for x in lines if x) + "\n"
