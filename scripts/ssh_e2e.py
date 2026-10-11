"""Сквозная проверка SSH-шлюза на запущенном стенде Docker Compose (admin → wss → координатор → sshd агента)."""
from __future__ import annotations

import asyncio
import json
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import websockets

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml")]


def sh(*a) -> str:
    return subprocess.run(list(a), capture_output=True, text=True, check=True).stdout


async def main() -> int:
    ca = Path(tempfile.mkdtemp()) / "root.crt"
    ca.write_text(sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt"), encoding="utf-8")
    users = sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap", "/demo/demo-users.txt")
    pw = dict(line.split(": ") for line in users.strip().splitlines())["administrator"]
    c = httpx.Client(base_url="https://localhost:8443", verify=str(ca), timeout=20)
    r = c.post("/api/auth/login", json={"username": "administrator", "password": pw})
    r.raise_for_status()
    csrf, cookie = r.json()["csrf_token"], c.cookies["lc_session"]
    wid = next(w["id"] for w in c.get("/api/workers").json() if w["name"] == "agent-1")
    chk = c.post(f"/api/workers/{wid}/check", headers={"X-CSRF-Token": csrf}).json()
    print("check:", chk)
    ctx = ssl.create_default_context(cafile=str(ca))
    ok = True
    async with websockets.connect(f"wss://localhost:8443/ws/ssh/{wid}", ssl=ctx,
                                  additional_headers={"Cookie": f"lc_session={cookie}", "Origin": "https://localhost:8443"}) as ws:
        await ws.send(json.dumps({"type": "auth", "csrf": csrf}))
        first = json.loads(await ws.recv())
        print("первый кадр:", first)
        ok &= first.get("type") == "ready"

        async def run(cmd: str, wait_for: str | None, timeout: float = 8.0) -> str:
            await ws.send(json.dumps({"type": "input", "data": cmd + "\r"}))
            buf = ""
            try:
                async with asyncio.timeout(timeout):
                    while True:
                        m = json.loads(await ws.recv())
                        if m["type"] == "output":
                            buf += m["data"]
                        elif m["type"] == "denied":
                            return "DENIED:" + m["rule"]
                        if wait_for and wait_for in buf:
                            return buf
            except TimeoutError:
                pass
            return buf

        out = await run("id -un", "downloader")
        print("id -un ->", "downloader" in out)
        ok &= "downloader" in out
        out = await run("rm -rf /", None)
        print("rm -rf / ->", out)
        ok &= out == "DENIED:rm_root"
        out = await run("sudo ls", None)
        print("sudo ls ->", out)
        ok &= out == "DENIED:escalation"
        out = await run("cat /run/secrets/worker-key", None)
        print("cat secrets ->", out)
        ok &= out == "DENIED:secrets_read"
        out = await run("df -h /data/videos", "Filesystem")
        print("df -> есть вывод:", "Filesystem" in out)
        ok &= "Filesystem" in out
        await ws.send(json.dumps({"type": "close"}))
    audit = c.get("/api/jobs/1/events", params={"q": "ssh"}).status_code
    print("итог:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
