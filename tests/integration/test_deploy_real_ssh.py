"""Установка и обновление агента на НАСТОЯЩЕМ сервере по SSH (раздел 5.1 и 24): контейнер с OpenSSH, без агента.

Координатор подключается по SSH (строгий known_hosts, ключ из файла), загружает пакет агента, создаёт virtualenv и
запускает агента; агент регистрируется, обрабатывает задание, затем самообновляется (настоящий os.execve) или откатывается
после неудачной сборки. Нужен Docker: pytest -m docker. Контейнер обращается к координатору и mock-сервису на хосте
через host.docker.internal.
"""
import asyncio
import shutil
import subprocess
import threading
import time
from pathlib import Path

import asyncssh
import httpx
import pytest
import uvicorn
from sqlalchemy.orm import Session

import lc_agent
import lc_common
from lc_common import bundle as bd
from lc_coordinator import models as m
from lc_coordinator.services import rollout
from tests.conftest import _free_port
from tests.integration.conftest import LiveCoord, wait_for
from tests.integration.test_agent_runner import conf_mock

pytestmark = pytest.mark.docker
IMAGE = "labcrawler/sshhost:1.0.0"


def sh(*a, timeout=120) -> str:
    return subprocess.run(list(a), capture_output=True, text=True, timeout=timeout).stdout


def docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_image():
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(["docker", "build", "-q", "-f", str(root / "deploy" / "Dockerfile"), "--target", "sshhost", "-t", IMAGE,
                        str(root)], capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        pytest.skip(f"образ sshhost не собран: {r.stderr[-200:]}")


class Host:
    """Запущенный контейнер-сервер и всё, что нужно для подключения к нему."""

    def __init__(self, tmp: Path):
        self.port = _free_port()
        self.name = f"lc-sshhost-{self.port}"
        key = asyncssh.generate_private_key("ssh-ed25519")
        self.client_key = tmp / "id_ed25519"
        self.client_key.write_bytes(key.export_private_key())
        (tmp / "authorized_keys").write_bytes(key.export_public_key())
        hk = asyncssh.generate_private_key("ssh-ed25519")
        (tmp / "host_key").write_bytes(hk.export_private_key())
        kt, b64 = hk.export_public_key().decode().split()[:2]
        self.known_hosts = tmp / "known_hosts"
        self.known_hosts.write_text(f"[127.0.0.1]:{self.port} {kt} {b64}\n", encoding="utf-8")
        subprocess.run(["docker", "run", "-d", "--name", self.name, "-p", f"{self.port}:22",
                        "--add-host", "host.docker.internal:host-gateway",
                        "-v", f"{tmp / 'authorized_keys'}:/run/secrets/authorized_keys:ro",
                        "-v", f"{tmp / 'host_key'}:/run/secrets/ssh_host_ed25519_key:ro", IMAGE],
                       check=True, capture_output=True, timeout=120)

    def exec(self, cmd: str, user="downloader") -> str:
        return sh("docker", "exec", "-u", user, self.name, "sh", "-c", cmd)

    def stop(self):
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True, timeout=60)


@pytest.fixture(scope="module")
def image():
    if not docker_ok():
        pytest.skip("Docker недоступен")
    build_image()


@pytest.fixture()
def host(image, tmp_path):
    h = Host(tmp_path)
    for _ in range(40):
        if "SSH" in sh("docker", "logs", h.name) or sh("docker", "exec", h.name, "pgrep", "sshd").strip():
            break
        time.sleep(0.5)
    yield h
    h.stop()


@pytest.fixture()
def public_mock():
    """mock-сервис, доступный из контейнера (слушает все интерфейсы хоста)."""
    from lc_mock.server import app as mock_app

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(mock_app, host="0.0.0.0", port=port, log_level="error", lifespan="off"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    local = f"http://127.0.0.1:{port}"
    httpx.post(f"{local}/_admin/reset")
    yield local, f"http://host.docker.internal:{port}"
    server.should_exit = True
    th.join(timeout=5)


@pytest.fixture()
def coord(lc_app, host):
    port = _free_port()
    lc = LiveCoord(port, settings_kw={"ssh_known_hosts": str(host.known_hosts), "public_url": f"http://host.docker.internal:{port}",
                                      "secure_cookies": False, "require_wss": False},
                   app_kw={"control_s": 0.5}, bind="0.0.0.0")
    lc.start()
    yield lc
    lc.stop()


def create_job(clients, host, mock_in_container, key_path, to=99):
    yaml = (f"job:\n  range: {{from: 0, to: {to}}}\n  chunk_size: 50\n  lease_seconds: 30\n  global_rate_limit_rps: 500\n"
            f"  url_template: \"{mock_in_container}/{{id}}\"\n  allowed_hosts: [host.docker.internal]\n"
            f"  request_timeout_seconds: 10\n"
            f"servers:\n  - {{name: real1, host: 127.0.0.1, ssh_port: {host.port}, ssh_user: downloader, ssh_key: '{key_path}',"
            f" threads: 4, storage_path: /data/videos, min_free_space_gb: 0}}\n")
    co, ho = clients["operator"]
    r = co.post("/api/jobs", json={"name": "real-ssh", "config_yaml": yaml}, headers=ho)
    assert r.status_code == 201, r.text
    return r.json()["id"]


class Api:
    """Клиент к ЖИВОМУ координатору (с known_hosts и public_url) от имени администратора."""

    def __init__(self, base, user="administrator", password="pw-admin-123"):
        self.c = httpx.Client(base_url=str(base), timeout=400)
        r = self.c.post("/api/auth/login", json={"username": user, "password": password})
        r.raise_for_status()
        self.h = {"X-CSRF-Token": r.json()["csrf_token"]}

    def post(self, path, json=None, params=None, timeout=400):
        return self.c.post(path, json=json, params=params, headers=self.h, timeout=timeout)

    def get(self, path):
        return self.c.get(path)


def wid_of(engine, name="real1"):
    with Session(engine) as s:
        return str(s.query(m.Worker).filter_by(name=name).one().id)


@pytest.fixture()
def new_sources(tmp_path):
    root = tmp_path / "v2"
    for pkg, mod in (("lc_agent", lc_agent), ("lc_common", lc_common)):
        shutil.copytree(Path(mod.__file__).parent, root / pkg, ignore=shutil.ignore_patterns("__pycache__"))
    with open(root / "lc_agent" / "__init__.py", "a", encoding="utf-8") as f:
        f.write("\n# версия 2 (реальное обновление)\n")
    dirs = {p: root / p for p in bd.PACKAGES}
    yield dirs
    rollout.configure_sources(None)


async def test_agent_is_installed_over_ssh_works_updates_itself_and_rolls_back(
        host, coord, public_mock, clients, engine, tmp_path, new_sources, monkeypatch):
    monkeypatch.setenv("LC_AGENT_DEPLOY_MODE", "ssh_venv")
    local_mock, mock_in_container = public_mock
    await conf_mock(local_mock, file_size=40_000)
    jid = create_job(clients, host, mock_in_container, host.client_key)
    wid = wid_of(engine)
    ca = Api(coord)

    # 1. проверка доступности по SSH с настоящим known_hosts
    chk = ca.post(f"/api/workers/{wid}/check")
    assert chk.status_code == 200 and chk.json()["ok"], chk.text

    # 2. установка: пакет, virtualenv, зависимости из PyPI, запуск, регистрация
    assert host.exec("test -e ~/lc-agent/venv/bin/python && echo yes || echo no").strip() == "no"          # агента нет
    dep = ca.post(f"/api/workers/{wid}/deploy", params={"wait_s": 150}, timeout=400)
    assert dep.status_code == 200, dep.text
    d = dep.json()
    assert d["ok"], d
    assert d["registered"] is True and d["mode"] == "nohup"                                                  # в контейнере нет systemd
    steps = {s["step"]: s for s in d["steps"]}
    assert {"mkdir", "upload", "venv", "deps", "extract", "verify", "restart"} <= set(steps)
    assert host.exec("id -un").strip() == "downloader" and host.exec("ps -eo user:20,args | grep '[l]c_agent' | head -1").startswith("downloader")
    assert host.exec("stat -c %a ~/lc-agent/enroll.token ~/lc-agent/run-agent.sh").split() == ["600", "700"]
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="real1").one()
        assert w.status == "online" and w.build_id == d["build_id"]
        audit = [a for a in s.query(m.AuditLog) if a.action == "worker.deploy"][0]
        assert "SECRET" not in str(audit.details) and audit.details["ok"] is True

    # 3. агент на настоящем сервере выполняет задание: файлы появляются на ЕГО диске
    co, ho = clients["operator"]
    co.post(f"/api/jobs/{jid}/start", headers=ho)

    def done():
        return clients["viewer"][0].get(f"/api/jobs/{jid}").json()["state"] == "completed"
    await wait_for(done, timeout=180, what="задание выполнено удалённым агентом")
    videos = host.exec("find /data/videos -name video.mp4 | wc -l").strip()
    assert videos == "10"
    items = clients["viewer"][0].get(f"/api/jobs/{jid}/items", params={"status": "completed"}).json()["items"]
    sums = host.exec("cd /data/videos && sha256sum */*/video.mp4 | cut -d' ' -f1 | sort").split()
    assert sorted(i["checksum"] for i in items) == sums                                                      # контрольные суммы сошлись

    # 4. повторная установка (обновление): зависимости не качаются заново, агент перезапущен и снова онлайн
    t0 = time.monotonic()
    dep2 = ca.post(f"/api/workers/{wid}/deploy", params={"wait_s": 90}, timeout=300).json()
    assert dep2["ok"] and dep2["registered"], dep2
    assert time.monotonic() - t0 < 60

    # 5. самообновление через настоящий os.execve на реальном сервере
    data, target, _ = None, None, None
    rollout.configure_sources(new_sources)
    target = rollout.package()[1]
    assert target != d["build_id"]
    assert ca.post("/api/agent/rollout", json={"enabled": True}).status_code == 200

    def updated():
        with Session(engine) as s:
            return s.query(m.Worker).filter_by(name="real1").one().build_id == target
    await wait_for(updated, timeout=120, what="агент перезапустился на новой сборке")
    assert host.exec("ls ~/lc-agent/state/updates/").split()[:2] and target in host.exec("cat ~/lc-agent/state/updates/pointer.json")
    await wait_for(lambda: ca.get("/api/agent/rollout").json()["updated_total"] == 1, timeout=60, what="обновление засчитано")
    assert '"confirmed": true' in host.exec("cat ~/lc-agent/state/updates/pointer.json")                     # новая сборка подтвердила работу
    assert host.exec("ps -eo pid | wc -l").strip()                                                           # процесс жив

    # 6. сломанная сборка: агент не должен «умереть» — после неудачных запусков откат на установленную версию
    ca.post("/api/agent/rollout", json={"enabled": False})
    broken = tmp_path / "broken"
    shutil.copytree(new_sources["lc_agent"].parent, broken)
    (broken / "lc_agent" / "__init__.py").write_text("raise RuntimeError('сломанная сборка')\n", encoding="utf-8")
    rollout.configure_sources({p: broken / p for p in bd.PACKAGES})
    bad = rollout.package()[1]
    monkeypatch.setattr(rollout, "TIMEOUT_S", 40.0)
    assert ca.post("/api/agent/rollout", json={"enabled": True, "reset_failures": True}).status_code == 200
    await wait_for(lambda: "disabled\": true" in host.exec("cat ~/lc-agent/state/updates/pointer.json"), timeout=120,
                   what="агент откатился после неудачных запусков")
    assert bad in host.exec("cat ~/lc-agent/state/updates/pointer.json")                                    # сборка помечена как неудачная
    await wait_for(lambda: ca.get("/api/workers").json()[0]["status"] == "online", timeout=60, what="агент снова на связи")
    with Session(engine) as s:
        assert s.query(m.Worker).filter_by(name="real1").one().build_id != bad
    await wait_for(lambda: ca.get("/api/agent/rollout").json()["enabled"] is False, timeout=90, what="раскатка остановлена")
    st = ca.get("/api/agent/rollout").json()
    assert bad in st["failed_builds"]
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="rollout.failed").count() >= 1
