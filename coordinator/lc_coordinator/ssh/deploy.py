"""Проверка доступности и установка/обновление агента на сервере по SSH (раздел 5.1).

Все значения, подставляемые в команды, экранируются (shlex.quote). Токен регистрации передаётся только файлом
через SFTP с правами 0600 и никогда не попадает в командные строки, журналы и ответы API.
"""
from __future__ import annotations

import asyncio
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path

from lc_common.logging import get_logger
from lc_coordinator.ssh.gateway import GatewayError, SshTarget

log = get_logger(component="deploy")

UNIT_TEMPLATE = """[Unit]
Description=LabCrawler agent
After=network-online.target

[Service]
ExecStart={python} -m lc_agent --coordinator {url} --name {name} --state-dir {state} --storage {storage} --enroll-token-file {token_file}
Restart=always
RestartSec=3
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths={state} {storage}

[Install]
WantedBy=default.target
"""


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


async def install_or_update_agent(connector, target: SshTarget, *, wheel: Path, coordinator_url: str, agent_name: str,
                                  storage_path: str, enroll_token: str | None, remote_dir: str = "lc-agent",
                                  pip_args: list[str] | None = None) -> DeployResult:
    """Загружает wheel, обновляет virtualenv и перезапускает службу (systemd --user, запасной вариант — nohup)."""
    res = DeployResult(ok=False)
    q = shlex.quote
    try:
        conn = await connector.connect(target)
    except GatewayError as e:
        res.error = str(e)
        return res
    base = remote_dir

    async def run(step: str, cmd: str, check: bool = True) -> str:
        r = await conn.run(cmd, check=False)
        ok = (r.exit_status == 0)
        res.steps.append({"step": step, "ok": ok, "exit": r.exit_status})
        if check and not ok:
            raise RuntimeError(f"{step}: код {r.exit_status}")
        return r.stdout or ""

    try:
        await run("mkdir", f"mkdir -p {q(base)} {q(base + '/state')} {q(storage_path)} ~/.config/systemd/user")
        async with conn.start_sftp_client() as sftp:
            await sftp.put(str(wheel), f"{base}/{wheel.name}")
            if enroll_token:
                tok_path = f"{base}/enroll.token"
                async with sftp.open(tok_path, "w") as f:
                    await f.write(enroll_token)
                await sftp.chmod(tok_path, 0o600)
            unit = UNIT_TEMPLATE.format(python=f"%h/{base}/venv/bin/python", url=coordinator_url, name=agent_name,
                                        state=f"%h/{base}/state", storage=storage_path, token_file=f"%h/{base}/enroll.token")
            async with sftp.open(".config/systemd/user/lc-agent.service", "w") as f:
                await f.write(unit)
        res.steps.append({"step": "upload", "ok": True})
        await run("venv", f"test -x {q(base + '/venv/bin/python')} || python3 -m venv {q(base + '/venv')}")
        pip = " ".join(q(a) for a in (pip_args or []))
        await run("pip", f"{q(base + '/venv/bin/pip')} install --quiet --upgrade {pip} {q(base + '/' + wheel.name)}")
        rc = await conn.run("systemctl --user daemon-reload && systemctl --user enable lc-agent && "
                            "systemctl --user restart lc-agent", check=False)
        if rc.exit_status != 0:   # нет systemd --user: запасной вариант
            await run("restart-fallback",
                      f"pkill -f 'lc_agent --coordinator' ; cd {q(base)} && nohup ./venv/bin/python -m lc_agent "
                      f"--coordinator {q(coordinator_url)} --name {q(agent_name)} --state-dir state --storage {q(storage_path)} "
                      f"--enroll-token-file enroll.token > agent.log 2>&1 &", check=False)
        res.steps.append({"step": "restart", "ok": True, "mode": "systemd" if rc.exit_status == 0 else "nohup"})
        res.ok = True
    except Exception as e:  # noqa: BLE001
        res.error = f"{type(e).__name__}: {e}"[:300]
    finally:
        conn.close()
    return res
