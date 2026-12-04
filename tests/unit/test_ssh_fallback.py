"""Тесты переключения SSH на запасной адрес (last_addr) и строгой проверки отпечатка хоста."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import asyncssh
import pytest

from lc_coordinator.ssh import deploy as deploy_mod
from lc_coordinator.ssh.deploy import DeployResult, install_or_update_agent
from lc_coordinator.ssh.gateway import AsyncsshConnector, GatewayError, SshTarget, target_for_worker


def _secrets(items: dict[str, str]):
    return SimpleNamespace(get=lambda ref: SimpleNamespace(reveal=lambda: items[ref]))


def test_target_for_worker_populates_valid_fallback():
    w = SimpleNamespace(
        name="worker-1", host="192.168.0.91", last_addr="100.86.100.69",
        ssh_port=22, ssh_user="downloader", auth_method="key", ssh_key_ref="/k",
    )
    t = target_for_worker(w)
    assert t.host == "192.168.0.91"
    assert t.fallback_hosts == ("100.86.100.69",)

    # Совпадающие, пустые и loopback адреса не добавляются
    for bad in (None, "", "192.168.0.91", "127.0.0.1", "::1", "localhost"):
        w.last_addr = bad
        assert target_for_worker(w).fallback_hosts == ()


@pytest.mark.asyncio
async def test_connect_falls_back_on_network_error_and_verifies_host_key(monkeypatch, tmp_path):
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
    other_key = asyncssh.generate_private_key("ssh-ed25519").convert_to_public()
    pub_str = host_key.export_public_key().decode("ascii").strip()

    base = tmp_path / "kh_base"
    extra = tmp_path / "kh_extra"
    base.write_text(f"192.168.0.91 {pub_str}\n", encoding="utf-8")

    conn_mgr = AsyncsshConnector(_secrets({"k": client_key.export_private_key().decode()}), str(base), known_hosts_extra=str(extra))
    attempts: list[str] = []

    class FakeConn:
        def get_server_host_key(self):
            return host_key

        def close(self):
            pass

    async def fake_connect(**kw):
        attempts.append(kw["host"])
        if kw["host"] == "192.168.0.91":
            raise asyncssh.ConnectionLost("Connection lost")
        kh = kw["known_hosts"]
        # Доверенный отпечаток с primary должен подходить для 100.86.100.69, а чужой — нет
        matched = kh.match("100.86.100.69", "100.86.100.69", 22)[0]
        assert any(k.export_public_key() == host_key.export_public_key() for k in matched)
        assert not any(k.export_public_key() == other_key.export_public_key() for k in matched)
        return FakeConn()

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    t = SshTarget(host="192.168.0.91", port=22, user="downloader", key_ref="k", fallback_hosts=("100.86.100.69",))
    conn, used = await conn_mgr.connect_with_host(t)
    assert used == "100.86.100.69"
    assert attempts == ["192.168.0.91", "100.86.100.69"]
    assert f"100.86.100.69 {pub_str}" in extra.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_connect_does_not_fallback_on_auth_or_hostkey_failure(monkeypatch, tmp_path):
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    host_pub = asyncssh.generate_private_key("ssh-ed25519").convert_to_public().export_public_key().decode("ascii").strip()
    base = tmp_path / "kh_base"
    base.write_text(f"192.168.0.91 {host_pub}\n", encoding="utf-8")

    conn_mgr = AsyncsshConnector(_secrets({"k": client_key.export_private_key().decode()}), str(base))
    attempts: list[str] = []

    async def deny_connect(**kw):
        attempts.append(kw["host"])
        raise asyncssh.PermissionDenied("Permission denied")

    monkeypatch.setattr(asyncssh, "connect", deny_connect)
    t = SshTarget(host="192.168.0.91", port=22, user="downloader", key_ref="k", fallback_hosts=("100.86.100.69",))
    with pytest.raises(GatewayError, match="PermissionDenied"):
        await conn_mgr.connect(t)
    assert attempts == ["192.168.0.91"]


@pytest.mark.asyncio
async def test_connect_rejects_untrusted_primary_even_with_fallback(monkeypatch, tmp_path):
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    base = tmp_path / "kh_empty"
    base.write_text("", encoding="utf-8")

    conn_mgr = AsyncsshConnector(_secrets({"k": client_key.export_private_key().decode()}), str(base))

    async def fake_connect(**kw):
        if kw["host"] == "192.168.0.91":
            raise asyncio.TimeoutError()
        kh = kw["known_hosts"]
        kh_obj = asyncssh.read_known_hosts(kh) if isinstance(kh, str) else kh
        # При отсутствии доверенного ключа в known_hosts проверка остаётся строгой (список пуст)
        assert kh_obj.match("100.86.100.69", "100.86.100.69", 22)[0] == []
        raise asyncssh.HostKeyNotVerifiable("untrusted")

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    t = SshTarget(host="192.168.0.91", port=22, user="downloader", key_ref="k", fallback_hosts=("100.86.100.69",))
    with pytest.raises(GatewayError, match="HostKeyNotVerifiable"):
        await conn_mgr.connect(t)


@pytest.mark.asyncio
async def test_install_or_update_agent_resolves_fallback_for_ansible(monkeypatch):
    deployed_hosts: list[str] = []

    async def fake_deploy(connector, target, **kw):
        deployed_hosts.append(target.host)
        return DeployResult(ok=True, build_id=kw["build_id"], mode="ansible-docker")

    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.ansible_available", lambda: True)
    monkeypatch.setattr("lc_coordinator.ssh.ansible_deploy.deploy_via_ansible", fake_deploy)
    monkeypatch.delenv("LC_AGENT_DEPLOY_MODE", raising=False)

    conn_mgr = AsyncsshConnector(None, None, insecure_hostkeys=True)

    async def fake_cwh(t):
        return SimpleNamespace(close=lambda: None), "100.86.100.69"

    monkeypatch.setattr(conn_mgr, "connect_with_host", fake_cwh)
    t = SshTarget(host="192.168.0.91", port=22, user="downloader", key_ref="k", fallback_hosts=("100.86.100.69",))
    res = await install_or_update_agent(
        conn_mgr, t, bundle=b"B", build_id="b1", coordinator_url="https://c",
        agent_name="worker-1", storage_path="/data/videos", enroll_token=None,
    )
    assert res.ok is True and deployed_hosts == ["100.86.100.69"]
    assert deploy_mod.DeployResult is DeployResult
