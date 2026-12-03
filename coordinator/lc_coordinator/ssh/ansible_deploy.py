"""Удалённое развёртывание Docker-агента на серверах через Ansible (SSH + пароль или приватный ключ)."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import tempfile
from pathlib import Path

from lc_common.logging import get_logger
from lc_coordinator.ssh.gateway import SshTarget

log = get_logger(component="ansible-deploy")

def _find_ansible_dir() -> Path:
    for base in (Path(__file__).resolve().parents[3], Path("/app"), Path.cwd()):
        cand = base / "deploy" / "ansible"
        if (cand / "deploy_agent.yml").is_file():
            return cand
    return Path(__file__).resolve().parents[3] / "deploy" / "ansible"


ANSIBLE_DIR = _find_ansible_dir()

def ansible_available() -> bool:
    return bool(shutil.which("ansible-playbook")) and (ANSIBLE_DIR / "deploy_agent.yml").is_file()


def _known_hosts_arg(connector) -> str:
    if getattr(connector, "insecure", False):
        return "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
    files = [p for p in (getattr(connector, "known_hosts", None), getattr(connector, "known_hosts_extra", None)) if p]
    if not files:
        return "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/dev/null"
    return "-o StrictHostKeyChecking=yes " + " ".join(f"-o UserKnownHostsFile={shlex.quote(str(p))}" for p in files)


def _ini_val(val: str) -> str:
    """Безопасное экранирование значения для Ansible INI inventory."""
    return "'" + str(val).replace("\\", "\\\\").replace("'", "\\'") + "'"


async def deploy_via_ansible(
    connector,
    target: SshTarget,
    *,
    bundle: bytes,
    build_id: str,
    coordinator_url: str,
    agent_name: str,
    storage_path: str,
    enroll_token: str | None,
    ca_pem: str | None = None,
    requirements: tuple[str, ...] = (),
    sudo_password: str | None = None,
    jump_target: SshTarget | None = None,
    timeout: float = 360.0,
):
    """Запустить Ansible playbook deploy_agent.yml для установки и старта контейнера агента на удалённой ВМ."""
    from lc_coordinator.ssh.deploy import DeployResult

    res = DeployResult(ok=False, build_id=build_id)
    playbook = ANSIBLE_DIR / "deploy_agent.yml"
    dockerfile = ANSIBLE_DIR / "files" / "Dockerfile.agent"
    if not playbook.is_file() or not dockerfile.is_file():
        res.error = "Не найдены файлы Ansible playbook (deploy/ansible/deploy_agent.yml)"
        return res

    secrets_to_mask: list[str] = []
    tmp = Path(tempfile.mkdtemp(prefix="lc-ansible-"))
    try:
        os.chmod(tmp, 0o700)
        ssh_common = ["-o IdentitiesOnly=yes", "-o ConnectTimeout=15", _known_hosts_arg(connector)]

        def materialize_key(ref: str, name: str) -> str:
            pem = connector.secrets.get(ref).reveal()
            secrets_to_mask.append(pem)
            kp = tmp / name
            kp.write_text(pem if pem.endswith("\n") else pem + "\n", encoding="utf-8")
            os.chmod(kp, 0o600)
            return str(kp)

        inv_parts = [
            f"target ansible_host={_ini_val(target.host)}",
            f"ansible_port={int(target.port)}",
            f"ansible_user={_ini_val(target.user)}",
            "ansible_python_interpreter=/usr/bin/python3",
        ]
        if target.key_ref:
            key_path = materialize_key(target.key_ref, "id_target")
            inv_parts.append(f"ansible_ssh_private_key_file={_ini_val(key_path)}")
            ssh_common.append("-o BatchMode=yes")
        elif target.password_ref:
            pw = connector.secrets.get(target.password_ref).reveal()
            secrets_to_mask.append(pw)
            inv_parts.append(f"ansible_password={_ini_val(pw)}")
        else:
            res.error = "для сервера не задан SSH-ключ или пароль"
            return res

        if sudo_password:
            secrets_to_mask.append(sudo_password)
            inv_parts.append(f"ansible_become_password={_ini_val(sudo_password)}")

        if jump_target is not None:
            j_opts = [f"-p {int(jump_target.port)}", _known_hosts_arg(connector)]
            if jump_target.key_ref:
                j_opts.append(f"-i {shlex.quote(materialize_key(jump_target.key_ref, 'id_jump'))}")
            j_proxy = f"ssh {' '.join(j_opts)} -W %h:%p {shlex.quote(f'{jump_target.user}@{jump_target.host}')}"
            ssh_common.append(f"-o ProxyCommand={shlex.quote(j_proxy)}")

        inv_parts.append(f"ansible_ssh_common_args={_ini_val(' '.join(ssh_common))}")
        inv_path = tmp / "inventory.ini"
        inv_path.write_text("[targets]\n" + " ".join(inv_parts) + "\n", encoding="utf-8")
        os.chmod(inv_path, 0o600)

        bundle_path = tmp / "bundle.tar.gz"
        bundle_path.write_bytes(bundle)
        reqs_path = tmp / "requirements.txt"
        reqs_path.write_text("\n".join(requirements or ("httpx>=0.27", "psutil>=6.0", "pydantic>=2.8", "boto3>=1.34")) + "\n",
                             encoding="utf-8")

        ca_path = tmp / "ca.crt"
        if ca_pem:
            ca_path.write_text(ca_pem.strip() + "\n", encoding="utf-8")

        tok_path = tmp / "enroll.token"
        if enroll_token:
            secrets_to_mask.append(enroll_token)
            tok_path.write_text(enroll_token, encoding="utf-8")
            os.chmod(tok_path, 0o600)

        vars_path = tmp / "vars.json"
        vars_path.write_text(json.dumps({
            "build_id": build_id,
            "coordinator_url": coordinator_url,
            "agent_name": agent_name,
            "storage_path": storage_path,
            "use_ca": bool(ca_pem),
            "has_token": bool(enroll_token),
            "bundle_path": str(bundle_path),
            "requirements_path": str(reqs_path),
            "dockerfile_path": str(dockerfile),
            "ca_path": str(ca_path),
            "token_path": str(tok_path),
        }), encoding="utf-8")
        os.chmod(vars_path, 0o600)

        env = os.environ.copy()
        env["ANSIBLE_CONFIG"] = str(ANSIBLE_DIR / "ansible.cfg")
        env["ANSIBLE_HOST_KEY_CHECKING"] = "False" if getattr(connector, "insecure", False) else "True"
        env["ANSIBLE_NOCOLOR"] = "1"
        env["ANSIBLE_LOCAL_TEMP"] = str(tmp / ".ansible-tmp")

        proc = await asyncio.create_subprocess_exec(
            "ansible-playbook", "-i", str(inv_path), "-e", f"@{vars_path}", str(playbook),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            res.error = "тайм-аут выполнения Ansible"
            return res

        text = (out_b.decode("utf-8", "ignore") + "\n" + err_b.decode("utf-8", "ignore")).strip()
        for sec in secrets_to_mask:
            if sec:
                text = text.replace(sec, "***")

        if proc.returncode == 0:
            res.steps.append({"step": "ansible", "ok": True, "exit": 0})
            res.mode = "ansible-docker"
            res.ok = True
        else:
            tail = [ln.strip() for ln in text.splitlines() if ln.strip()][-4:]
            res.steps.append({"step": "ansible", "ok": False, "exit": proc.returncode})
            res.error = f"Ansible ({proc.returncode}): {' | '.join(tail)}"[:300]
            log.warning("ansible deploy failed", target=target.name, rc=proc.returncode, detail=" | ".join(tail)[:400])
        return res
    except Exception as e:  # noqa: BLE001
        res.error = f"{type(e).__name__}: {e}"[:300]
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
