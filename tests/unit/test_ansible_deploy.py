"""Модульные тесты для удалённого развёртывания Docker-агента через Ansible и чистоты production-конфига."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from lc_coordinator.ssh import deploy as deploy_mod
from lc_coordinator.ssh.ansible_deploy import ANSIBLE_DIR, ansible_available, deploy_via_ansible
from lc_coordinator.ssh.deploy import DeployResult, install_or_update_agent
from lc_coordinator.ssh.gateway import AsyncsshConnector, SshTarget

ROOT = Path(__file__).resolve().parents[2]


def _fake_connector(secrets: dict[str, str], *, insecure: bool = False, known_hosts: str | None = "/kh"):
    store = SimpleNamespace(get=lambda ref: SimpleNamespace(reveal=lambda: secrets[ref]))
    return SimpleNamespace(secrets=store, insecure=insecure, known_hosts=known_hosts, known_hosts_extra=None)


def test_ansible_artifacts_valid_and_contain_docker_deploy():
    assert (ANSIBLE_DIR / "ansible.cfg").is_file()
    assert (ANSIBLE_DIR / "files" / "Dockerfile.agent").is_file()
    data = yaml.safe_load((ANSIBLE_DIR / "deploy_agent.yml").read_text(encoding="utf-8"))
    assert isinstance(data, list) and len(data) == 1
    play = data[0]
    assert play["hosts"] == "targets"
    assert play["gather_facts"] is False
    tasks_by_name = {t["name"]: t for t in play["tasks"]}
    assert "Передача одноразового токена регистрации" in tasks_by_name
    tok_task = tasks_by_name["Передача одноразового токена регистрации"]
    assert tok_task["no_log"] is True
    assert tok_task["ansible.builtin.copy"]["mode"] == "0600"
    run_task = tasks_by_name["Запуск контейнера агента lc-agent"]
    argv_expr = run_task["ansible.builtin.command"]["argv"]
    assert "'--network', 'host'" in argv_expr
    assert "'--name', 'lc-agent'" in argv_expr
    assert "labcrawler/remote-agent:" in argv_expr


def test_production_compose_and_ui_have_no_mock_or_local_agents():
    root_compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    svcs = root_compose["services"]
    assert "mock" not in svcs
    assert not any(k.startswith("agent-") for k in svcs)
    assert svcs["bootstrap"]["command"] == [
        "python", "-m", "lc_coordinator.cli", "bootstrap-demo", "--agents", "0", "--out-dir", "/demo",
    ]
    assert svcs["coordinator-1"]["environment"]["LC_AGENT_DEPLOY_MODE"] == "ansible"
    assert svcs["coordinator-2"]["environment"]["LC_AGENT_DEPLOY_MODE"] == "ansible"

    test_compose = yaml.safe_load((ROOT / "deploy" / "compose.test.yml").read_text(encoding="utf-8"))
    assert "postgres" in test_compose["services"]
    assert "5433:5432" in test_compose["services"]["postgres"]["ports"]

    jobs_html = (ROOT / "coordinator" / "lc_coordinator" / "web" / "templates" / "jobs.html").read_text(encoding="utf-8")
    assert "kinescope.io" in jobs_html
    assert "mock:9000" not in jobs_html
    assert "http://mock" not in jobs_html


@pytest.mark.asyncio
async def test_deploy_via_ansible_key_auth_jump_and_cleanup(monkeypatch, tmp_path):
    captured: dict[str, object] = {}
    tmp_dirs: list[Path] = []
    kh = tmp_path / "known_hosts"
    kh.write_text("", encoding="utf-8")

    async def fake_exec(*cmd, stdout=None, stderr=None, env=None):
        inv_path = Path(cmd[cmd.index("-i") + 1])
        vars_path = Path(cmd[cmd.index("-e") + 1].lstrip("@"))
        tmp_dirs.append(inv_path.parent)
        captured["cmd"] = list(cmd)
        captured["env"] = dict(env or {})
        captured["inventory"] = inv_path.read_text(encoding="utf-8")
        captured["vars"] = json.loads(vars_path.read_text(encoding="utf-8"))
        captured["bundle_bytes"] = Path(captured["vars"]["bundle_path"]).read_bytes()
        captured["token_text"] = Path(captured["vars"]["token_path"]).read_text(encoding="utf-8")
        captured["ca_text"] = Path(captured["vars"]["ca_path"]).read_text(encoding="utf-8")
        return SimpleNamespace(
            returncode=0,
            communicate=lambda: asyncio.sleep(0, result=(b"ok\n", b"")),
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    conn = _fake_connector({"k1": "PRIV_KEY_MAIN", "kj": "PRIV_KEY_JUMP"}, known_hosts=str(kh))
    target = SshTarget(name="w1", host="10.0.0.10", port=2222, user="ubuntu", key_ref="k1")
    jump = SshTarget(name="bastion", host="10.0.0.1", port=22, user="jumpuser", key_ref="kj")

    res = await deploy_via_ansible(
        conn, target,
        bundle=b"TARBUNDLE", build_id="b123",
        coordinator_url="https://coordinator-tls:8443", agent_name="worker-1",
        storage_path="/data/videos", enroll_token="TOK_SECRET",
        ca_pem="-----BEGIN CERTIFICATE-----\nABC\n-----END CERTIFICATE-----",
        sudo_password="SUDO_SECRET", jump_target=jump,
    )

    assert res.ok is True
    assert res.mode == "ansible-docker"
    inv = str(captured["inventory"])
    assert "ansible_host='10.0.0.10'" in inv
    assert "ansible_port=2222" in inv
    assert "ansible_user='ubuntu'" in inv
    assert "ansible_ssh_private_key_file=" in inv
    assert "ansible_become_password='SUDO_SECRET'" in inv
    assert "BatchMode=yes" in inv
    assert "StrictHostKeyChecking=yes" in inv
    assert "ProxyCommand=" in inv
    assert "jumpuser@10.0.0.1" in inv
    assert captured["bundle_bytes"] == b"TARBUNDLE"
    assert captured["token_text"] == "TOK_SECRET"
    assert "BEGIN CERTIFICATE" in str(captured["ca_text"])
    assert captured["env"]["ANSIBLE_HOST_KEY_CHECKING"] == "True"
    assert all(not d.exists() for d in tmp_dirs)


@pytest.mark.asyncio
async def test_deploy_via_ansible_password_auth_and_scrubs_secrets_on_failure(monkeypatch):
    async def fake_exec(*cmd, stdout=None, stderr=None, env=None):
        inv_path = Path(cmd[cmd.index("-i") + 1])
        inv = inv_path.read_text(encoding="utf-8")
        assert "ansible_password='SSH_PASS_SECRET'" in inv
        assert "StrictHostKeyChecking=no" in inv
        err = b"fatal: SSH_PASS_SECRET sudo SUDO_PASS_SECRET token ENROLL_SECRET failed\n"
        return SimpleNamespace(
            returncode=2,
            communicate=lambda: asyncio.sleep(0, result=(b"", err)),
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    conn = _fake_connector({"pw1": "SSH_PASS_SECRET"}, insecure=True, known_hosts=None)
    target = SshTarget(name="w2", host="192.168.1.20", port=22, user="root", key_ref=None, password_ref="pw1")

    res = await deploy_via_ansible(
        conn, target,
        bundle=b"B", build_id="b1", coordinator_url="https://coord:8443",
        agent_name="w2", storage_path="/data/videos", enroll_token="ENROLL_SECRET",
        sudo_password="SUDO_PASS_SECRET",
    )

    assert res.ok is False
    assert res.error is not None and res.error.startswith("Ansible (2):")
    for sec in ("SSH_PASS_SECRET", "SUDO_PASS_SECRET", "ENROLL_SECRET"):
        assert sec not in res.error
    assert "***" in res.error


@pytest.mark.asyncio
async def test_deploy_via_ansible_missing_creds_and_timeout(monkeypatch):
    conn = _fake_connector({})
    target_empty = SshTarget(name="w3", host="10.0.0.3", port=22, user="root", key_ref=None)
    res_empty = await deploy_via_ansible(
        conn, target_empty, bundle=b"B", build_id="b1",
        coordinator_url="https://c", agent_name="w3", storage_path="/data", enroll_token=None,
    )
    assert res_empty.ok is False
    assert "SSH-ключ или пароль" in (res_empty.error or "")

    killed = {"flag": False}

    class SlowProc:
        returncode = None

        def kill(self):
            killed["flag"] = True

        async def wait(self):
            return -9

        async def communicate(self):
            await asyncio.sleep(5)
            return b"", b""

    async def fake_exec(*cmd, stdout=None, stderr=None, env=None):
        return SlowProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    conn2 = _fake_connector({"pw": "pw"})
    target_pw = SshTarget(name="w4", host="10.0.0.4", port=22, user="root", key_ref=None, password_ref="pw")
    res_to = await deploy_via_ansible(
        conn2, target_pw, bundle=b"B", build_id="b1",
        coordinator_url="https://c", agent_name="w4", storage_path="/data", enroll_token=None, timeout=0.02,
    )
    assert res_to.ok is False
    assert killed["flag"] is True
    assert "тайм-аут" in (res_to.error or "")


@pytest.mark.asyncio
async def test_install_or_update_agent_routes_to_ansible_when_enabled(monkeypatch):
    calls: list[str] = []

    async def fake_deploy_via_ansible(connector, target, **kw):
        calls.append(target.name)
        return DeployResult(ok=True, build_id=kw["build_id"], mode="ansible-docker")

    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.ansible_available", lambda: True)
    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.deploy_via_ansible", fake_deploy_via_ansible)
    monkeypatch.delenv("LC_AGENT_DEPLOY_MODE", raising=False)

    conn = AsyncsshConnector(None, None)
    conn.insecure = True
    target = SshTarget(name="vm-1", host="10.0.0.5", port=22, user="root", key_ref=None, password_ref="pw")
    res = await install_or_update_agent(
        conn, target, bundle=b"B", build_id="b9", coordinator_url="https://c",
        agent_name="vm-1", storage_path="/data/videos", enroll_token="t1",
    )
    assert res.ok is True and res.mode == "ansible-docker"
    assert calls == ["vm-1"]

    # В режиме ssh_venv Ansible не вызывается
    monkeypatch.setenv("LC_AGENT_DEPLOY_MODE", "ssh_venv")
    async def fail_connect(_t):
        raise deploy_mod.GatewayError("no ssh in test")

    monkeypatch.setattr(conn, "connect", fail_connect)
    res2 = await install_or_update_agent(
        conn, target, bundle=b"B", build_id="b9", coordinator_url="https://c",
        agent_name="vm-1", storage_path="/data/videos", enroll_token="t1",
    )
    assert res2.ok is False and "no ssh in test" in (res2.error or "")
    assert calls == ["vm-1"]


def test_ansible_available_depends_on_binary(monkeypatch):
    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.shutil.which", lambda name: "/usr/bin/ansible-playbook")
    assert ansible_available() is True
    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.shutil.which", lambda name: None)
    assert ansible_available() is False


def test_github_install_script_is_valid():
    raw = (ROOT / "install.sh").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "install.sh не должен содержать UTF-8 BOM"
    assert b"\r\n" not in raw, "install.sh должен иметь переводы строк LF"
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "MizukuYT/labcrawler.git" in text
    assert "compose up -d --build" in text
    assert "newgrp" not in text
    assert "coordinator-1" in text
    assert "mock" not in text.lower() or "mock не" in text.lower()

    ps_raw = (ROOT / "install.ps1").read_bytes()
    assert not ps_raw.startswith(b"\xef\xbb\xbf"), "install.ps1 не должен содержать UTF-8 BOM (иначе падает irm | iex в PS 5.1)"
    ps_text = ps_raw.decode("utf-8")
    assert "MizukuYT/labcrawler.git" in ps_text
    assert "docker compose up -d --build" in ps_text
    assert "coordinator-1" in ps_text
