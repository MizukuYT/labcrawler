"""Демонстрация дополнительных заданий повышенной сложности (раздел 24 спецификации) на стенде Docker Compose.

    python scripts/gen_secrets.py
    python scripts/demo_advanced.py              # поднимает стенд (профиль advanced), проходит все шаги, печатает итог
    python scripts/demo_advanced.py --no-up      # стенд уже запущен
    python scripts/demo_advanced.py --skip-update  # без пересборки координаторов (шаг автообновления агентов)

Шаги (PASS/FAIL по каждому):
  A01 высокая доступность координатора      A08 автоуправление пропускной способностью
  A02 подписанные сообщения агентов         A09 дедупликация по контрольной сумме
  A03 запуск задания со всеми возможностями A10 репликация в объектное хранилище (S3)
  A04 автомасштабирование агентов           A11 квоты на задания и пользователей
  A05 установка агента на чистый сервер по SSH  A12 уведомления (webhook, Telegram, почта)
  A06 раздельные очереди проверки и загрузки    A13 прогноз заполнения дисков
  A07 адаптивный размер блоков              A14 распределённая трассировка
  A15 автоматическое обновление агентов (поэтапно, настоящий execve в контейнерах)
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml"), "--profile", "advanced"]
MOCK = "http://localhost:9000"
S3 = "http://localhost:9090"
BUCKET = "lc-archive"
ENV = {**os.environ, "LC_DEMO_PROFILE": "advanced"}
RESULTS: list[tuple[str, str, bool, str]] = []


def sh(*a: str, check: bool = True, timeout: int = 900, env: dict | None = None) -> str:
    r = subprocess.run(list(a), capture_output=True, text=True, timeout=timeout, env=env or ENV)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(a)}: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.stdout


def wait(fn, timeout=120.0, step=2.0):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(step)
    raise TimeoutError(f"не дождались ({last})")


class Demo:
    def __init__(self, a):
        self.a = a
        self.c: httpx.Client
        self.csrf = ""
        self.job = 0
        self.build_before = ""
        self.ca = ""

    # ------------------------------------------------------------ вспомогательное
    def tls_ca(self) -> str:
        tmp = Path(tempfile.mkdtemp()) / "root.crt"
        wait(lambda: tmp.write_text(sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt",
                                       check=False).strip() + "\n", encoding="utf-8") or tmp.stat().st_size > 50, 120)
        return str(tmp)

    def passwords(self) -> dict[str, str]:
        out = sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap", "/demo/demo-users.txt")
        return dict(line.split(": ") for line in out.strip().splitlines())

    def login(self, user="administrator") -> httpx.Client:
        pw = self.passwords()[user]
        c = httpx.Client(base_url="https://localhost:8443", verify=self.ca, timeout=60)
        r = c.post("/api/auth/login", json={"username": user, "password": pw})
        r.raise_for_status()
        c.headers["X-CSRF-Token"] = r.json()["csrf_token"]
        return c

    def workers(self) -> dict[str, dict]:
        return {w["name"]: w for w in self.c.get("/api/workers").json()}

    def job_json(self) -> dict:
        return self.c.get(f"/api/jobs/{self.job}").json()

    def insights(self) -> dict:
        return self.c.get(f"/api/jobs/{self.job}/insights").json()

    def psql(self, sql: str) -> str:
        return sh(*COMPOSE, "exec", "-T", "postgres", "psql", "-U", "lc", "-d", "lc", "-At", "-c", sql).strip()

    def mock(self, path: str, body: dict | list | None = None):
        return httpx.post(f"{MOCK}{path}", json=body or {}, timeout=15)

    def step(self, code: str, title: str, fn) -> None:
        print(f"\n[{code}] {title}", flush=True)
        try:
            detail, ok = fn() or "", True
        except Exception as e:  # noqa: BLE001
            detail, ok = f"{type(e).__name__}: {e}", False
        RESULTS.append((code, title, ok, str(detail)))
        print(f"      {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    # ------------------------------------------------------------ подготовка
    def setup(self):
        if not self.a.no_up:
            from gen_secrets import ensure_secrets

            ensure_secrets()
            sh(*COMPOSE, "down", "-v", "--remove-orphans", check=False, timeout=300)
            sh(*COMPOSE, "up", "-d", "--build", timeout=2400)
        self.ca = self.tls_ca()
        wait(lambda: httpx.get("https://localhost:8443/api/health", verify=self.ca, timeout=5).json()["status"] == "ok", 240)
        self.c = self.login()
        wait(lambda: len([w for w in self.workers().values() if w["status"] == "online"]) >= 4, 300)
        import boto3

        s3 = boto3.client("s3", endpoint_url=S3, region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="y")
        def ensure_bucket():
            try:
                s3.head_bucket(Bucket=BUCKET)
            except Exception:  # noqa: BLE001 — бакета нет (или хранилище ещё запускается): создаём
                s3.create_bucket(Bucket=BUCKET)
            return True

        wait(ensure_bucket, 120)
        self.s3 = s3
        self.build_before = self.c.get("/api/agent/rollout").json()["target_build"]

    # ------------------------------------------------------------ шаги
    def a01(self):
        cl = wait(lambda: (lambda c: c if len([n for n in c["nodes"] if n["alive"]]) == 2 else None)(self.c.get("/api/cluster").json()), 120)
        leader = next(n["node_id"] for n in cl["nodes"] if n["is_leader"])
        follower = next(n["node_id"] for n in cl["nodes"] if not n["is_leader"])
        t0, errors, calls = time.monotonic(), 0, 0
        sh(*COMPOSE, "kill", leader)
        new_leader = None
        while time.monotonic() - t0 < 60:
            try:
                calls += 1
                c2 = self.c.get("/api/cluster", timeout=10).json()
                nodes = {n["node_id"]: n for n in c2["nodes"]}
                if nodes.get(follower, {}).get("is_leader"):
                    new_leader = time.monotonic() - t0
                    break
            except Exception:  # noqa: BLE001
                errors += 1
            time.sleep(1)
        assert new_leader is not None, "лидерство не перешло ко второму экземпляру"
        sh(*COMPOSE, "start", leader)
        wait(lambda: len([n for n in self.c.get("/api/cluster").json()["nodes"] if n["alive"]]) == 2, 90)
        return (f"лидер {leader} остановлен; лидером стал {follower} через {new_leader:.0f} с; API отвечал через балансировщик "
                f"({calls} запросов, ошибок {errors}); {leader} вернулся ведомым")

    def a02(self):
        script = ("import json,httpx;st=json.load(open('/home/downloader/state/state.json'));"
                  "r=httpx.post(st['coordinator']+'/api/workers/'+st['worker_id']+'/heartbeat',"
                  "headers={'Authorization':'Bearer '+st['token'],'X-Agent-Api':'1'},json={'agent_version':'1'},verify='/home/downloader/ca.crt');"
                  "print(r.status_code, r.json().get('detail'))")
        out = sh(*COMPOSE, "exec", "-T", "agent-1", "python", "-c", script).strip()
        assert out.startswith("401") and "подпись" in out, out
        n = int(self.psql("select count(*) from events where op='agent.signature_rejected'"))
        assert n >= 1
        return f"запрос с верным токеном, но без подписи отклонён: «{out}»; событий о подмене в журнале: {n}; штатные агенты работают с подписью"

    def a03(self):
        self.mock("/_admin/reset")
        self.mock("/_admin/config", {"latency_ms": 20, "file_size": 3 * 1024 * 1024, "slow_bps": 6 * 1024 * 1024, "content_groups": 6})
        servers = "".join(
            f"  - {{name: agent-{i}, host: agent-{i}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
            f"threads: {t}, min_free_space_gb: 1, storage_path: /data/videos}}\n" for i, t in ((1, 4), (2, 8), (3, 16)))
        servers += ("  - {name: agent-4, host: agent-4, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
                    "threads: 6, min_free_space_gb: 1, storage_path: /data/videos, standby: true}\n"
                    "  - {name: sshhost, host: sshhost, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
                    "threads: 8, min_free_space_gb: 1, storage_path: /data/videos, standby: true}\n")
        yaml = (f"job:\n  range: {{from: 0, to: {self.a.ids}}}\n  chunk_size: 150\n  lease_seconds: 20\n  global_rate_limit_rps: 60\n"
                "  url_template: \"http://mock:9000/{id}\"\n  allowed_hosts: [mock]\n  request_timeout_seconds: 20\n"
                "  adaptive_chunks: {enabled: true, target_seconds: 15, min_size: 20, max_size: 600}\n"
                "  dedup: {mode: link}\n"
                f"  replication: {{enabled: true, kind: s3, endpoint_url: 'http://s3:9090', bucket: {BUCKET}, prefix: adv,"
                " access_key_ref: /run/secrets/s3_access, secret_key_ref: /run/secrets/s3_secret}\n"
                "  bandwidth: {limit_mbps: 800, auto: true, min_mbps: 40}\n"
                "  autoscale: {enabled: true, min_servers: 1, scale_up_eta_s: 40, scale_down_eta_s: 5, cooldown_s: 15}\n"
                f"servers:\n{servers}")
        r = self.c.post("/api/jobs", json={"name": "advanced", "config_yaml": yaml})
        r.raise_for_status()
        self.job = r.json()["id"]
        self.c.post(f"/api/jobs/{self.job}/start").raise_for_status()
        wait(lambda: self.job_json()["state"] == "running", 60)
        wait(lambda: self.job_json()["stats"]["processed"] > 100, 240)
        return f"задание #{self.job}: адаптивные блоки, дедупликация, репликация в S3, авто-скорость, автомасштабирование (резерв: agent-4, sshhost)"

    def a04(self):
        ev = wait(lambda: self.psql("select message from events where op='autoscale.up' order by id limit 1"), 240, 3)
        wait(lambda: int(self.psql("select count(*) from range_chunks c join workers w on w.id=c.leased_by "
                                   "where w.name='agent-4'")) > 0, 240, 3)
        ins = self.insights()
        return f"{ev}; резервный agent-4 взял блоки; активных серверов {ins['autoscale']['active']}"

    def a05(self):
        wid = self.workers()["sshhost"]["id"]
        chk = self.c.post(f"/api/workers/{wid}/check").json()
        assert chk["ok"], chk
        assert "no" == sh(*COMPOSE, "exec", "-T", "sshhost", "sh", "-c",
                          "test -e /home/downloader/lc-agent/venv/bin/python && echo yes || echo no").strip(), "агент уже установлен"
        dep = self.c.post(f"/api/workers/{wid}/deploy", params={"wait_s": 240}, timeout=600).json()
        assert dep["ok"] and dep["registered"], dep
        who = sh(*COMPOSE, "exec", "-T", "sshhost", "sh", "-c", "ps -eo user:20,args | grep '[l]c_agent' | head -1").strip()
        assert who.startswith("downloader"), who
        return (f"SSH-проверка и установка на чистый сервер sshhost: {dep['mode']}, сборка {dep['build_id']}; агент зарегистрирован, "
                f"работает от непривилегированного пользователя ({len(dep['steps'])} шагов)")

    def a06(self):
        ins = self.insights()
        w = {x["name"]: x for x in ins["workers"]}
        assert all(w[n]["check_queue"] is not None and w[n]["download_queue"] is not None for n in ("agent-1", "agent-2", "agent-3"))
        r = self.c.patch(f"/api/jobs/{self.job}/live", json={"download_threads": {"agent-1": 2}})
        r.raise_for_status()
        wait(lambda: {x["name"]: x for x in self.insights()["workers"]}["agent-1"]["download_threads"] == 2, 40)
        return ("у каждого сервера свои очереди: проверки (потоки = threads) и загрузки (download_threads); agent-1: потоки загрузок изменены "
                "на 2 без остановки задания; очередь загрузок видна в «Серверах» и в сводке задания")

    def a07(self):
        # размеры подстраиваются по истории завершённых блоков: ждём, пока её накопится достаточно
        wait(lambda: int(self.psql("select count(*) from range_chunks where status='done'")) >= 8, 600, 5)
        sizes = self.psql("select min(range_end-range_start+1)||'/'||max(range_end-range_start+1) from range_chunks")
        lo, hi = map(int, sizes.split("/"))
        w = {x["name"]: x["next_chunk_size"] for x in self.insights()["workers"]}
        assert hi > lo, sizes
        assert w["agent-3"] > w["agent-1"], w
        return f"размеры блоков от {lo} до {hi} ID; следующий блок: agent-3 (16 потоков) — {w['agent-3']}, agent-1 (4 потока) — {w['agent-1']}"

    def a08(self):
        j0 = self.job_json()["stats"]["bytes_downloaded"]
        t0 = time.monotonic()
        time.sleep(20)
        free = (self.job_json()["stats"]["bytes_downloaded"] - j0) / (time.monotonic() - t0)
        self.c.patch(f"/api/jobs/{self.job}/live", json={"bandwidth_limit_mbps": 16, "bandwidth_auto": False}).raise_for_status()
        wait(lambda: self.insights()["bandwidth"]["shares"] and sum(self.insights()["bandwidth"]["shares"].values()) <= 16.5, 60)
        time.sleep(15)
        j1 = self.job_json()["stats"]["bytes_downloaded"]
        t1 = time.monotonic()
        time.sleep(30)
        capped = (self.job_json()["stats"]["bytes_downloaded"] - j1) / (time.monotonic() - t1)
        shares = self.insights()["bandwidth"]["shares"]
        self.c.patch(f"/api/jobs/{self.job}/live", json={"bandwidth_limit_mbps": 800, "bandwidth_auto": True}).raise_for_status()
        assert capped <= 2.0 * 1024 * 1024 * 1.5, (free, capped)      # потолок 16 Мбит/с = 2 МБ/с (+ запас на всплески)
        return (f"без ограничения ≈ {free / 1048576:.1f} МБ/с; с потолком 16 Мбит/с ≈ {capped / 1048576:.1f} МБ/с; доли серверов "
                f"(Мбит/с): {shares}; потолок затем возвращён (800, авто-режим AIMD)")

    def a09(self):
        ins = wait(lambda: (lambda i: i if i["dedup"]["duplicates"] > 0 else None)(self.insights()), 240, 5)
        links = 0
        for k in (1, 2, 3, 4):
            out = sh(*COMPOSE, "exec", "-T", f"agent-{k}", "sh", "-c", "find /data/videos -name video.mp4 -links +1 2>/dev/null | wc -l", check=False)
            links += int(out.strip() or 0)
        assert links > 0
        return (f"дубликатов по SHA-256: {ins['dedup']['duplicates']} из {ins['dedup']['files']}, сэкономлено "
                f"{ins['dedup']['saved_bytes'] // 1048576} МБ; жёстких ссылок на дисках агентов: {links}")

    def a10(self):
        ins = wait(lambda: (lambda i: i if i["replication"]["replicated"] >= 10 else None)(self.insights()), 240, 5)
        objs = self.s3.list_objects_v2(Bucket=BUCKET, Prefix="adv/").get("Contents", [])
        vids = [o for o in objs if o["Key"].endswith("video.mp4")]
        assert vids
        row = self.psql("select replica_uri, checksum from files where replica_uri is not null limit 1").split("|")
        key = row[0].split(f"{BUCKET}/", 1)[1]
        body = self.s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        assert hashlib.sha256(body).hexdigest() == row[1]
        return (f"в бакете {BUCKET}: {len(vids)} видеофайлов; координатор знает {ins['replication']['replicated']} реплик; "
                f"SHA-256 объекта {key} совпал с контрольной суммой загрузки")

    def a11(self):
        op = self.login("operator")
        uid = next(u["id"] for u in self.c.get("/api/users").json() if u["username"] == "operator")
        self.c.put(f"/api/users/{uid}/quota", json={"max_active_jobs": 1}).raise_for_status()
        def cfg(n):      # отдельный «пустой» сервер: существующие серверы и их настройки задание квот не затрагивает
            return ("job: {range: {from: 0, to: 99}, threads: 2, url_template: \"http://mock:9000/{id}\", allowed_hosts: [mock]}\n"
                    f"servers: [{{name: qdummy{n}, host: none, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 1}}]\n")
        first = op.post("/api/jobs", json={"name": "q1", "config_yaml": cfg(1)})
        second = op.post("/api/jobs", json={"name": "q2", "config_yaml": cfg(2)})
        self.c.put(f"/api/users/{uid}/quota", json={}).raise_for_status()
        assert first.status_code == 201 and second.status_code == 403, (first.status_code, second.status_code)
        return f"квота operator «1 незавершённое задание»: первое задание принято (201), второе отклонено (403): {second.json()['detail']}"

    def a12(self):
        httpx.delete(f"{MOCK}/_sink", timeout=10)
        ops = ["job.", "autoscale.", "alert.", "quota."]
        specs = [
            {"name": "webhook-демо", "kind": "webhook", "min_level": "INFO", "ops": ops, "config": {"url": "http://mock:9000/_sink/webhook"}},
            {"name": "telegram-демо", "kind": "telegram", "min_level": "INFO", "ops": ops,
             "config": {"bot_token_ref": "/run/secrets/session_secret", "chat_id": "42", "api_base": "http://mock:9000"}},
            {"name": "почта-демо", "kind": "email", "min_level": "INFO", "ops": ops,
             "config": {"smtp_host": "mock", "smtp_port": 1025, "security": "none", "from_addr": "labcrawler@example.org",
                        "to_addrs": ["ops@example.org"]}}]
        for old in self.c.get("/api/notifications/channels").json():          # повтор шага на том же стенде: каналы с теми же именами
            if old["name"] in {s["name"] for s in specs}:
                self.c.delete(f"/api/notifications/channels/{old['id']}")
        ids = []
        for s in specs:
            r = self.c.post("/api/notifications/channels", json=s)
            r.raise_for_status()
            ids.append(r.json()["id"])
        assert all(self.c.post(f"/api/notifications/channels/{i}/test").json()["ok"] for i in ids)
        # реальные события job.start/job.pause/job.resume — на отдельном небольшом задании (основное к этому шагу может уже
        # завершиться, и тогда его нельзя приостановить)
        cfg = ("job: {range: {from: 0, to: 99}, threads: 2, url_template: \"http://mock:9000/{id}\", allowed_hosts: [mock]}\n"
               "servers: [{name: notifydummy, host: none, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 1}]\n")
        nj = self.c.post("/api/jobs", json={"name": "notify", "config_yaml": cfg})
        nj.raise_for_status()
        nid = nj.json()["id"]
        self.c.post(f"/api/jobs/{nid}/start").raise_for_status()
        self.c.post(f"/api/jobs/{nid}/pause").raise_for_status()
        wait(lambda: self.c.get(f"/api/jobs/{nid}").json()["state"] == "paused", 90)
        self.c.post(f"/api/jobs/{nid}/resume").raise_for_status()
        self.c.post(f"/api/jobs/{nid}/stop")
        def got():
            s = {k: httpx.get(f"{MOCK}/_sink/{k}", timeout=10).json() for k in ("webhook", "telegram", "mail")}
            return s if all(len(v) >= 3 for v in s.values()) else None
        s = wait(got, 90, 3)
        assert any("job.pause" in (m["json"] or {}).get("subject", "") for m in s["webhook"])
        return (f"каналы webhook/Telegram/почта: получено сообщений {len(s['webhook'])}/{len(s['telegram'])}/{len(s['mail'])} "
                "(проверка канала + реальные события job.pause/job.resume)")

    def a13(self):
        def fc():
            ws = [w for w in self.c.get("/api/workers").json() if w.get("disk_forecast")]
            return ws or None
        ws = wait(fc, 240, 5)
        w = ws[0]
        f = w["disk_forecast"]
        eta = "—" if f["eta_reserve_s"] is None else "%.1f ч" % (f["eta_reserve_s"] / 3600)
        return ("%s: расход места %.2f МБ/с (R² %.2f), свободно %.0f ГБ; до исчерпания резерва %s; серверов с прогнозом: %d"
                % (w["name"], abs(f["slope_bps"]) / 1048576, f["r2"], f["free_bytes"] / 1e9, eta, len(ws)))

    def a14(self):
        def pick():
            lst = self.c.get("/api/traces", params={"job_id": self.job, "limit": 300}).json()
            return next((t for t in lst if len(t["services"]) >= 2 and t["spans"] >= 5), None)
        tr = wait(pick, 120, 5)
        full = self.c.get(f"/api/traces/{tr['trace_id']}").json()
        names = {s["name"] for s in full["spans"]}
        assert any("lease" in n for n in names) and "agent.chunk" in names
        return (f"трейс {tr['trace_id'][:12]}…: {len(full['spans'])} спанов, участники {', '.join(full['services'])}, "
                f"длительность {full['duration_ms'] / 1000:.1f} с; страница https://localhost:8443/traces/{tr['trace_id']}")

    def a15(self):
        if self.a.skip_update:
            return "пропущено (--skip-update)"
        if self.job_json()["state"] in ("running", "paused"):
            self.c.post(f"/api/jobs/{self.job}/stop")                          # агенты простаивают: обновление чистое
            wait(lambda: self.job_json()["state"] == "stopped", 120)
        sh("docker", "build", "-q", "-f", str(ROOT / "deploy" / "Dockerfile"), "--target", "app", "--build-arg", "AGENT_REV=2",
           "-t", "labcrawler/app:2.0", str(ROOT), timeout=1800)
        env2 = {**ENV, "LC_COORD_IMAGE": "labcrawler/app:2.0"}
        for name in ("coordinator-1", "coordinator-2"):                         # поочерёдно: API всё время доступно
            sh(*COMPOSE, "up", "-d", "--no-build", "--no-deps", name, env=env2, timeout=300)
            wait(lambda: len([n for n in self.c.get("/api/cluster").json()["nodes"] if n["alive"]]) >= 1, 90)
            time.sleep(8)
        target = wait(lambda: (lambda b: b if b != self.build_before else None)(self.c.get("/api/agent/rollout").json()["target_build"]), 120)
        self.c.post("/api/agent/rollout", json={"enabled": True, "reset_failures": True}).raise_for_status()
        def all_new():
            st = self.c.get("/api/agent/rollout").json()
            online = [w for w in st["workers"] if w["status"] == "online"]
            return st if online and all(w["build_id"] == target for w in online) else None
        st = wait(all_new, 900, 5)
        return (f"координаторы пересобраны с новой сборкой агента {target} (была {self.build_before}); раскатка по одному: "
                f"обновлено серверов {st['updated_total']}, все online-агенты на сборке {target}")

    def run(self):
        print("== подготовка стенда ==", flush=True)
        self.setup()
        if self.a.only:                         # повтор отдельных шагов на уже работающем стенде
            self.job = max((j["id"] for j in self.c.get("/api/jobs").json() if j["name"] == "advanced"), default=0)
        for code, title, fn in [
            ("A01", "Высокая доступность координатора (два экземпляра, лидер)", self.a01),
            ("A02", "Подписанные служебные сообщения между координатором и агентами", self.a02),
            ("A03", "Запуск задания со всеми возможностями раздела 24", self.a03),
            ("A04", "Автоматическое масштабирование агентов", self.a04),
            ("A05", "Установка агента на чистый сервер по SSH", self.a05),
            ("A06", "Раздельные очереди проверки и скачивания", self.a06),
            ("A07", "Адаптивный размер блоков по скорости сервера", self.a07),
            ("A08", "Автоматическое управление пропускной способностью", self.a08),
            ("A09", "Дедупликация по контрольной сумме", self.a09),
            ("A10", "Репликация файлов в объектное хранилище", self.a10),
            ("A11", "Квоты на задания и пользователей", self.a11),
            ("A12", "Уведомления по почте и в мессенджеры", self.a12),
            ("A13", "Прогноз заполнения дисков", self.a13),
            ("A14", "Распределённая трассировка запросов", self.a14),
            ("A15", "Автоматическое обновление агентов", self.a15),
        ]:
            if not self.a.only or code in self.a.only.split(","):
                self.step(code, title, fn)
        print("\n== итог ==")
        for code, title, ok, detail in RESULTS:
            print(f"{'PASS' if ok else 'FAIL'}  {code}. {title}")
        bad = [r for r in RESULTS if not r[2]]
        print(f"\n{'ВСЕ ШАГИ ПРОЙДЕНЫ' if not bad else f'ПРОВАЛЕНО ШАГОВ: {len(bad)}'}")
        return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-up", action="store_true")
    ap.add_argument("--skip-update", action="store_true")
    ap.add_argument("--only", default="", help="выполнить только указанные шаги, например A14,A15 (стенд должен работать: --no-up)")
    ap.add_argument("--ids", type=int, default=40000)
    return Demo(ap.parse_args()).run()


if __name__ == "__main__":
    sys.exit(main())
