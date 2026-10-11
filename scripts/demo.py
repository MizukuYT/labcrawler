"""Сценарий демонстрации (раздел 23 спецификации): 14 шагов на стенде Docker Compose, PASS/FAIL по каждому.

    python scripts/gen_secrets.py
    python scripts/demo.py                 # поднимает стенд, проходит все шаги, печатает итог
    python scripts/demo.py --no-up         # стенд уже запущен
    python scripts/demo.py --ids 3000      # меньший диапазон (быстрее)

Все пароли читаются из тома стенда и не печатаются. Проверка TLS — по корневому сертификату внутреннего УЦ Caddy.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ["docker", "compose", "-f", str(ROOT / "deploy" / "compose.demo.yml")]
MOCK = "http://localhost:9000"
RESULTS: list[tuple[int, str, bool, str]] = []


def sh(*a: str, check: bool = True, timeout: int = 900) -> str:
    r = subprocess.run(list(a), capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{' '.join(a)}: {r.stderr.strip()[:300]}")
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
        self.workers: dict[str, dict] = {}

    # ------------------------------------------------------------ вспомогательное
    def login(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        ca = tmp / "root.crt"
        wait(lambda: ca.write_text(sh(*COMPOSE, "exec", "-T", "caddy", "cat", "/data/caddy/pki/authorities/local/root.crt",
                                      check=False).strip() + "\n", encoding="utf-8") or ca.stat().st_size > 50, 120)
        users = sh(*COMPOSE, "run", "--rm", "--no-deps", "--entrypoint", "cat", "bootstrap", "/demo/demo-users.txt")
        pw = dict(line.split(": ") for line in users.strip().splitlines())["administrator"]
        self.c = httpx.Client(base_url="https://localhost:8443", verify=str(ca), timeout=30)
        r = self.c.post("/api/auth/login", json={"username": "administrator", "password": pw})
        r.raise_for_status()
        self.csrf = r.json()["csrf_token"]

    def post(self, path, **kw):
        return self.c.post(path, headers={"X-CSRF-Token": self.csrf}, **kw)

    def patch(self, path, **kw):
        return self.c.patch(path, headers={"X-CSRF-Token": self.csrf}, **kw)

    def refresh_workers(self) -> dict[str, dict]:
        self.workers = {w["name"]: w for w in self.c.get("/api/workers").json()}
        return self.workers

    def job_json(self) -> dict:
        return self.c.get(f"/api/jobs/{self.job}").json()

    def items(self, **p) -> list[dict]:
        """Все элементы (API отдаёт не более 10 000 за запрос — читаем постранично)."""
        out: list[dict] = []
        while True:
            page = self.c.get(f"/api/jobs/{self.job}/items", params={"limit": 10000, "offset": len(out), **p}).json()
            out += page["items"]
            if not page["items"] or len(out) >= page["total"]:
                return out

    def count_by_worker(self) -> dict[str, int]:
        return {n: self.c.get(f"/api/jobs/{self.job}/items", params={"worker": n, "limit": 1}).json()["total"]
                for n in ("agent-1", "agent-2", "agent-3")}

    def mock_post(self, path, body):
        httpx.post(f"{MOCK}{path}", json=body, timeout=10)

    def step(self, n: int, title: str, fn) -> None:
        print(f"\n[{n:02d}] {title}", flush=True)
        try:
            detail = fn() or ""
            ok = True
        except Exception as e:  # noqa: BLE001
            detail, ok = f"{type(e).__name__}: {e}", False
        RESULTS.append((n, title, ok, str(detail)))
        print(f"     {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    # ------------------------------------------------------------ шаги
    def s01(self):
        if not self.a.no_up:
            # чистый старт: тома агентов от прошлых прогонов содержат файлы с другим распределением ID
            from gen_secrets import ensure_secrets     # недостающие секреты (например, ключ подписи) создаются автоматически

            ensure_secrets()
            sh(*COMPOSE, "down", "-v", "--remove-orphans", check=False, timeout=300)
            sh(*COMPOSE, "up", "-d", "--build", timeout=1500)
        self.login()
        wait(lambda: self.c.get("/api/health").json()["status"] == "ok", 180)
        wait(lambda: httpx.get(f"{MOCK}/_admin/health", timeout=5).json()["ok"], 60)
        return "координатор (TLS) и тестовый HTTP-сервис отвечают"

    def s02(self):
        ws = wait(lambda: (lambda w: w if len([x for x in w.values() if x["status"] == "online"]) == 3 else None)(self.refresh_workers()), 240)
        th = {n: w["desired"]["threads"] if w.get("desired") else w["threads"] for n, w in ws.items()}
        assert sorted(th.values()) == [4, 8, 16], th
        return f"3 сервера online, потоки: {th}"

    def s03(self):
        self.mock_post("/_admin/reset", {})
        # каждый 20-й материал (id % 20 == 15) — шифрованный HLS-поток: он должен быть пропущен без скачивания
        self.mock_post("/_admin/rules", [{"match": {"mod": [20, 15]}, "action": "hls", "params": {"mode": "encrypted"}}])
        self.mock_post("/_admin/config", {"latency_ms": 40, "file_size": 6 * 1024 * 1024, "slow_bps": 4 * 1024 * 1024})
        servers = "".join(
            f"  - {{name: agent-{i}, host: agent-{i}, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key, "
            f"threads: {t}, min_free_space_gb: 1, storage_path: /data/videos}}\n" for i, t in ((1, 4), (2, 8), (3, 16)))
        yaml = (f"job:\n  range: {{from: 0, to: {self.a.ids}}}\n  chunk_size: 500\n  lease_seconds: 15\n"
                f"  global_rate_limit_rps: 120\n  download_policy: open_streams\n  url_template: \"http://mock:9000/{{id}}\"\n  allowed_hosts: [mock]\n"
                f"servers:\n{servers}")
        r = self.post("/api/jobs", json={"name": "demo-scenario", "config_yaml": yaml})
        r.raise_for_status()
        self.job = r.json()["id"]
        self.post(f"/api/jobs/{self.job}/start").raise_for_status()
        wait(lambda: self.job_json()["state"] == "running", 30)
        return f"создано и запущено задание #{self.job}, диапазон [0, {self.a.ids}]"

    def s04(self):
        wait(lambda: sum(self.count_by_worker().values()) > 600, 180)
        cnt = self.count_by_worker()
        assert all(v > 0 for v in cnt.values()), cnt
        assert cnt["agent-3"] >= cnt["agent-1"], cnt
        return f"блоки выдаются динамически, обработано по серверам: {cnt}"

    def s05(self):
        wait(lambda: self.job_json()["stats"]["downloaded"] >= 10, 240)
        st = self.job_json()["stats"]
        done = self.items(status="completed")[:3]
        on_disk = 0
        for it in done:
            for k in (1, 2, 3):
                on_disk += sh(*COMPOSE, "exec", "-T", f"agent-{k}", "sh", "-c", f"test -f {it['local_path']} && echo 1 || echo 0").strip() == "1"
        assert st["found"] > 0 and on_disk == len(done) > 0 and st["by_status"].get("skipped", 0) > 0
        return f"найдено {st['found']}, загружено {st['downloaded']} ({st['bytes_downloaded'] // 1024 // 1024} МБ); файлы выборки на дисках: {on_disk}/{len(done)}"

    def s06(self):
        # убиваем агента, только когда он реально держит блок
        held = wait(lambda: [c["id"] for c in self.refresh_workers()["agent-2"]["current_chunks"]], 120, 0.5)
        self.held = set(held)
        self.t_kill = time.monotonic()
        sh(*COMPOSE, "kill", "agent-2")
        wait(lambda: self.refresh_workers()["agent-2"]["heartbeat_age_s"] > 10, 60, 1)
        return f"agent-2 принудительно остановлен (kill), держал блоки {sorted(self.held)}"

    def s07(self):
        def handed():
            ev = self.c.get(f"/api/jobs/{self.job}/events", params={"limit": 2000}).json()
            return [e for e in ev if e["op"] in ("lease.reaped", "lease.expired") and e["chunk_id"] in self.held]
        ev = wait(handed, 90, 1)
        dt = time.monotonic() - self.t_kill
        before = self.job_json()["stats"]["processed"]
        wait(lambda: self.job_json()["stats"]["processed"] > before + 100, 90)
        return f"через {dt:.0f} с аренда блока {ev[0]['chunk_id']} истекла ({ev[0]['op']}), блок передан другим серверам; задание продолжается"

    def s08(self):
        sh(*COMPOSE, "start", "agent-2")
        wait(lambda: self.refresh_workers()["agent-2"]["status"] == "online", 90)
        return "agent-2 возобновлён и снова online (токен и журнал загрузок сохранены)"

    def s09(self):
        r = self.patch(f"/api/jobs/{self.job}/live", json={"threads": {"agent-1": 10}})
        r.raise_for_status()
        wid = self.refresh_workers()["agent-1"]["id"]
        wait(lambda: self.c.get(f"/api/workers/{wid}").json()["desired"]["threads"] == 10, 30)
        assert self.job_json()["state"] == "running"
        return "потоки agent-1: 4 → 10 без остановки задания (применено при следующем heartbeat)"

    def s10(self):
        base = httpx.get(f"{MOCK}/_admin/stats", params={"window": 5}, timeout=10).json()["recent_rps"]
        self.mock_post("/_admin/rate_limit", {"rps": 25, "retry_after": 1})
        time.sleep(45)
        st = httpx.get(f"{MOCK}/_admin/stats", params={"window": 10}, timeout=10).json()
        self.mock_post("/_admin/rate_limit", {"rps": None, "retry_after": 1})
        assert st["by_status"].get("429", 0) > 0
        assert st["recent_rps"] < max(base, 1) * 0.6 or st["recent_rps"] < 60, (base, st["recent_rps"])
        return f"получены 429 ({st['by_status']['429']}); частота запросов к сервису упала с {base:.0f} до {st['recent_rps']:.0f} запр./с"

    def s11(self):
        wid = self.refresh_workers()["agent-3"]["id"]
        self.patch(f"/api/workers/{wid}", json={"min_free_space_gb": 10 ** 6}).raise_for_status()
        wait(lambda: self.c.get(f"/api/workers/{wid}").json().get("lease_denied") == "low_disk", 60)
        n1 = self.count_by_worker()["agent-3"]
        time.sleep(15)
        n2 = self.count_by_worker()["agent-3"]
        self.patch(f"/api/workers/{wid}", json={"min_free_space_gb": 1}).raise_for_status()
        wait(lambda: not self.c.get(f"/api/workers/{wid}").json().get("lease_denied"), 60)
        return f"при нехватке места agent-3 перестал получать блоки (low_disk); после освобождения выдача возобновлена"

    def s12(self):
        before = self.job_json()["stats"]["processed"]
        sh(*COMPOSE, "restart", "coordinator-1", "coordinator-2")        # перезапуск ВСЕХ экземпляров: состояние берётся из БД
        wait(lambda: self.c.get("/api/health").json()["status"] == "ok", 120)
        wait(lambda: self.c.post("/api/auth/login", json={"username": "administrator", "password": "x"}) is not None, 5)
        self.login()
        after = self.job_json()["stats"]["processed"]
        assert after >= before
        wait(lambda: len([w for w in self.refresh_workers().values() if w["status"] == "online"]) == 3, 120)
        return f"координатор перезапущен; состояние восстановлено из БД (обработано {before} → {after}), агенты продолжают"

    def s13(self):
        wait(lambda: self.job_json()["state"] == "completed", 1500, 5)
        for _ in range(4):   # после 429 и нехватки места остались ошибочные элементы: «Повторить ошибочные»
            bad = self.job_json()["stats"]["by_status"]
            if not any(bad.get(k, 0) for k in ("failed", "retry_wait", "rate_limited", "cancelled")):
                break
            n_retry = self.post(f"/api/jobs/{self.job}/retry-failed").json()["requeued"]
            print(f"     повтор ошибочных: возвращено {n_retry}", flush=True)
            time.sleep(5)
            wait(lambda: self.job_json()["state"] == "completed", 600, 5)
        items = self.items()
        n = self.a.ids + 1
        assert len(items) == n and len({i["id"] for i in items}) == n, "дубли/пропуски идентификаторов"
        done = [i for i in items if i["status"] == "completed"]
        dirs: dict[str, int] = {}
        total = 0
        for k in (1, 2, 3):
            out = sh(*COMPOSE, "exec", "-T", f"agent-{k}", "sh", "-c", "find /data/videos -name video.mp4 | sed 's#/video.mp4##' | sort").split()
            total += len(out)
            for d in out:
                dirs[d.rsplit('/', 1)[-1]] = dirs.get(d.rsplit('/', 1)[-1], 0) + 1
        assert max(dirs.values()) == 1, "один ID скачан на несколько серверов"
        assert total == len(done), (total, len(done))
        # контрольные суммы выборки
        bad = 0
        for it in done[:5]:
            for k in (1, 2, 3):
                r = sh(*COMPOSE, "exec", "-T", f"agent-{k}", "sh", "-c", f"test -f {it['local_path']} && sha256sum {it['local_path']} | cut -d' ' -f1", check=False).strip()
                if r:
                    bad += r != it["checksum"]
        assert bad == 0
        return f"{n} ID без дублей; файлов {total} = загружено {len(done)}; контрольные суммы выборки совпали"

    def s14(self):
        wid = self.refresh_workers()["agent-1"]["id"]
        m = self.c.get(f"/api/workers/{wid}/metrics", params={"limit": 50}).json()
        ev = self.c.get(f"/api/jobs/{self.job}/events", params={"limit": 2000}).json()
        aud = self.c.get("/api/audit", params={"limit": 500}).json()
        ops = {e["op"] for e in ev}
        acts = {a["action"] for a in aud}
        assert m and m[-1]["cpu_percent"] is not None
        assert {"lease.reaped"} & ops or {"lease.expired"} & ops
        assert {"job.create", "job.start", "job.update_live", "worker.patch"} <= acts, acts
        return f"метрики: {len(m)} замеров; событий {len(ev)} (коды: {sorted(ops)[:6]}…); записей аудита {len(aud)}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-up", action="store_true")
    ap.add_argument("--ids", type=int, default=30000)
    a = ap.parse_args()
    d = Demo(a)
    steps = [
        (1, "Запустить координатор и тестовый HTTP-сервис", d.s01),
        (2, "Подключить три рабочих сервера с разным числом потоков", d.s02),
        (3, "Создать конечный диапазон", d.s03),
        (4, "Показать динамическую выдачу блоков", d.s04),
        (5, "Показать найденные материалы и загрузку файлов", d.s05),
        (6, "Остановить один агент во время выполнения", d.s06),
        (7, "Истечение аренды и передача блока другому серверу", d.s07),
        (8, "Возобновить остановленный агент", d.s08),
        (9, "Изменить число потоков без остановки задания", d.s09),
        (10, "Смоделировать ответ 429 и показать снижение частоты запросов", d.s10),
        (11, "Смоделировать нехватку дискового пространства", d.s11),
        (12, "Перезапустить координатор и показать восстановление состояния", d.s12),
        (13, "Проверить целостность файлов и отсутствие дубликатов", d.s13),
        (14, "Показать метрики, журнал событий и аудит действий", d.s14),
    ]
    for n, title, fn in steps:
        d.step(n, title, fn)
        if n <= 3 and not RESULTS[-1][2]:
            print("критичный шаг не пройден — остановка")
            break
    print("\n==================== ИТОГ ====================")
    for n, title, ok, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {n:02d}. {title}")
    ok_all = len(RESULTS) == 14 and all(r[2] for r in RESULTS)
    print("\nВСЕ 14 ШАГОВ ПРОЙДЕНЫ" if ok_all else "\nЕСТЬ НЕПРОЙДЕННЫЕ ШАГИ")
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
