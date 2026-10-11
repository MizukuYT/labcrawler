"""Смоук-тест развёртывания: docker compose (TLS, три агента без root, SSH-шлюз). Запуск: pytest -m docker."""
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml")]
pytestmark = pytest.mark.docker


def sh(*args, check=True, timeout=600):
    r = subprocess.run(list(args), capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"{' '.join(args)}\n{r.stdout}\n{r.stderr}")
    return r.stdout


@pytest.fixture(scope="module")
def stack():
    if not shutil.which("docker"):
        pytest.skip("docker не установлен")
    if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        pytest.skip("docker daemon не запущен")
    sh(sys_python(), str(ROOT / "scripts" / "gen_secrets.py"))
    sh(*COMPOSE, "up", "-d", "--build", timeout=1500)
    yield
    if not keep():
        sh(*COMPOSE, "down", "-v", check=False)


def sys_python():
    import sys
    return sys.executable


def keep():
    import os
    return os.environ.get("LC_KEEP_STACK") == "1"


def wait(fn, timeout=180, what="условие"):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(2)
    raise AssertionError(f"не дождались: {what} ({last})")


def ca_file(tmp: Path) -> str:
    """Корневой сертификат внутреннего УЦ Caddy: проверяем TLS по нему, а не отключаем проверку."""
    path = tmp / "caddy-root.crt"
    if not path.exists():
        pem = wait(lambda: sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt", check=False)
                   .strip() or None, timeout=120, what="корневой сертификат Caddy")
        path.write_text(pem + chr(10), encoding="utf-8")
    return str(path)


def client(tmp_path_factory, timeout=15):
    return httpx.Client(base_url="https://localhost:8443", verify=ca_file(tmp_path_factory.getbasetemp()), timeout=timeout)


def creds(role):
    out = sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap", "/demo/demo-users.txt", check=False)
    m = re.search(rf"^{role}: (\S+)$", out, re.M)
    assert m, "нет учётных данных демо"
    return m.group(1)


def test_stack_is_healthy_over_tls_with_three_online_agents(stack, tmp_path_factory):
    c = client(tmp_path_factory)
    wait(lambda: c.get("/api/health").json()["status"] == "ok", what="здоровье координатора")
    http_redirect = httpx.get("http://localhost:8080/", follow_redirects=False, timeout=10)
    assert http_redirect.status_code in (301, 308) and http_redirect.headers["location"].startswith("https://")
    r = c.post("/api/auth/login", json={"username": "viewer", "password": creds("viewer")})
    assert r.status_code == 200
    online = lambda: [w for w in c.get("/api/workers").json() if w["status"] == "online"]
    wait(lambda: len(online()) == 3, timeout=240, what="три агента online")           # критерий 2
    names = {w["name"] for w in online()}
    assert names == {"agent-1", "agent-2", "agent-3"}
    assert {w["desired"]["threads"] for w in online() if w["desired"]} == {4, 8, 16}


def test_agents_run_without_root_and_network_is_restricted(stack):
    for n in (1, 2, 3):
        uid = sh(*COMPOSE, "exec", "-T", f"agent-{n}", "sh", "-c", "ps -o user= -C python | sort -u").split()
        assert "root" not in uid and "downloader" in uid, uid
    r = sh(*COMPOSE, "exec", "-T", "agent-1", "python", "-c",
           "import socket;socket.setdefaulttimeout(3);\ntry: socket.create_connection(('1.1.1.1',53));print('open')\nexcept Exception as e: print('blocked')",
           check=False)
    assert "blocked" in r                                                                # у агента нет выхода в интернет


def test_job_progresses_and_files_appear_without_duplicates(stack, tmp_path_factory):
    c = client(tmp_path_factory, timeout=30)
    csrf = c.post("/api/auth/login", json={"username": "operator", "password": creds("operator")}).json()["csrf_token"]
    jobs = c.get("/api/jobs").json()
    jid = jobs[0]["id"]
    if jobs[0]["state"] == "created":
        assert c.post(f"/api/jobs/{jid}/start", headers={"X-CSRF-Token": csrf}).status_code == 200
    wait(lambda: c.get(f"/api/jobs/{jid}").json()["state"] == "completed", timeout=600, what="завершение задания")
    items = c.get(f"/api/jobs/{jid}/items", params={"limit": 10000}).json()["items"]
    assert len(items) == 5001 and len({i["id"] for i in items}) == 5001
    done = [i for i in items if i["status"] == "completed"]
    assert len(done) == 501 or len(done) > 400
    for n in (1, 2, 3):
        listing = sh(*COMPOSE, "exec", "-T", f"agent-{n}", "sh", "-c", "find /data/videos -name 'video.mp4' | wc -l")
        assert int(listing.strip()) > 0
    total_files = sum(int(sh(*COMPOSE, "exec", "-T", f"agent-{n}", "sh", "-c", "find /data/videos -name 'video.mp4' | wc -l").strip()) for n in (1, 2, 3))
    assert total_files == len(done)                                                      # критерий 5: ровно по файлу на ID


def test_two_coordinators_one_leader_failover_keeps_api_alive(stack, tmp_path_factory):
    """Высокая доступность (раздел 24): два экземпляра, один лидер; лидер убит — API доступен, лидерство переходит ко второму."""
    c = client(tmp_path_factory)
    c.post("/api/auth/login", json={"username": "viewer", "password": creds("viewer")}).raise_for_status()
    cl = wait(lambda: (lambda x: x if len([n for n in x["nodes"] if n["alive"]]) == 2 else None)(c.get("/api/cluster").json()),
              timeout=120, what="два экземпляра координатора")
    leaders = [n["node_id"] for n in cl["nodes"] if n["is_leader"]]
    assert len(leaders) == 1
    follower = next(n["node_id"] for n in cl["nodes"] if not n["is_leader"])
    sh(*COMPOSE, "kill", leaders[0])
    errors = 0
    for _ in range(20):                                   # запросы через балансировщик не должны обрываться
        try:
            assert c.get("/api/health").status_code == 200
        except Exception:  # noqa: BLE001
            errors += 1
        time.sleep(0.5)
    assert errors <= 1
    wait(lambda: any(n["node_id"] == follower and n["is_leader"] for n in c.get("/api/cluster").json()["nodes"]),
         timeout=60, what="второй экземпляр стал лидером")
    sh(*COMPOSE, "start", leaders[0])
    wait(lambda: len([n for n in c.get("/api/cluster").json()["nodes"] if n["alive"]]) == 2, timeout=90, what="узел вернулся")


def test_unsigned_agent_requests_are_rejected_by_the_stack(stack):
    """Подписанные сообщения (раздел 24): запрос с верным токеном агента, но без подписи, отклоняется."""
    script = ("import json,httpx;st=json.load(open('/home/downloader/state/state.json'));"
              "r=httpx.post(st['coordinator']+'/api/workers/'+st['worker_id']+'/heartbeat',"
              "headers={'Authorization':'Bearer '+st['token'],'X-Agent-Api':'1'},json={'agent_version':'1'},"
              "verify='/home/downloader/ca.crt');print(r.status_code)")
    assert sh(*COMPOSE, "exec", "-T", "agent-1", "python", "-c", script).strip() == "401"
