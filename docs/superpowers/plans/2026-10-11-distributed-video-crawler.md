# Распределённая система обнаружения и загрузки видеоматериалов — План реализации

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Реализовать координатор, агентов, веб-интерфейс, БД и mock-сервис, полностью закрывающие разделы 1–23 лабораторной работы и все 17 критериев приёмки.

**Architecture:** Координатор (FastAPI + PostgreSQL) хранит всё состояние и выдаёт агентам небольшие арендуемые блоки диапазона (lease, `FOR UPDATE SKIP LOCKED`, fencing по `attempt`). Агент (asyncio + httpx) самостоятельно проверяет ID пачкой потоков, скачивает файлы с докачкой и шлёт идемпотентные результаты. Веб-интерфейс — серверный (Jinja2 + HTMX, опрос раз в 3 с). Mock-сервис эмулирует kinescope.io и сценарии отказов.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy 2 + Alembic, PostgreSQL 16, httpx, asyncssh, psutil, structlog, pydantic v2, pytest + pytest-asyncio + hypothesis, locust (нагрузка), Docker Compose, Jinja2 + HTMX + xterm.js (локальные статические файлы).

**Spec:** `C:\Users\Mizuku\Downloads\ЛАБОРАТОРНАЯ_РАБОТА_1(1).pdf` (16 стр.). Решения сверх спеки, принятые с заказчиком (студентом): реальный целевой сервис `kinescope.io` — только обнаружение и метаданные; скачивание — только при явно разрешённой прямой ссылке (источник `DirectFileSource`), демонстрируется на mock; HLS-сборка из сегментов **не** реализуется (`download_not_allowed` → `skipped`). Разведка 2026-10-11: `http://kinescope.io/{id}` → 301 на https → для существующего ID 308 на `/{shortcode}` → 200 HTML со `playerOptions` (JSON), JSON-LD и oEmbed; для несуществующего — 404 `404 page not found`; прямой ссылки на файл и флага разрешения скачивания на странице нет.

## Global Constraints

- Целевой URL по шаблону `http://kinescope.io/{id}`; базовый адрес — параметр задания `base_url` (в тестах — mock).
- `{id}` — целое неотрицательное; хранить как `BIGINT`.
- Формат диапазона: `[A,B]` → A..B включительно; `A` → 0..A включительно; `[A,]` → от A без верхней границы; пусто → от 0 без верхней границы; для конечного `A <= B`; CLI-эквивалент `--from A --to B` (нет `--from` → 0, нет `--to` → открытая граница).
- Блоки: размер настраиваемый, по умолчанию 5000 (рекомендация спеки 1 000–10 000); блок `[range_start, range_end]` включительно, без пропусков и пересечений.
- Аренда: heartbeat каждые 5 с, срок аренды 30 с, возврат просроченных блоков — фоновая задача каждые 5 с ⇒ восстановление ≤ 2×5 + 30 = 40 с (+5 с тика).
- Модель доставки at-least-once; все записи результатов идемпотентны.
- Статусы идентификатора ровно: `pending, checking, not_found, found, download_queued, downloading, completed, skipped, forbidden, rate_limited, retry_wait, failed, cancelled`.
- Состояния задания ровно: `created, validating, running, pausing, paused, stopping, stopped, completed, failed`; завершённое задание нельзя вернуть в `running` без явной операции «перезапуск» (новая попытка `job_attempt`).
- Формула задержки: `retry_delay = min(max_delay, base_delay * 2^attempt) + jitter`; обработка `Retry-After`; при росте 429/5xx нагрузка снижается автоматически; рост потоков не отключает глобальный лимит rps.
- Лимиты раздельные: проверка страниц и загрузка файлов; глобальный rps, rps на сервер, число соединений. Значения по умолчанию для реального хоста консервативные: `global_rate_limit_rps: 2`; пример из спеки (`20`) используется только в mock-конфиге.
- 401/403 → `forbidden`, без попыток обхода; редиректы только на разрешённые хосты (`allowed_hosts`), максимум 5.
- Структура файлов: `{storage_path}/{id-prefix}/{id}/metadata.json` и `video.{ext}`; `id-prefix = str(id)[:3]`; загрузка в `video.{ext}.part`, затем проверка размера + checksum (SHA-256) и атомарный `os.replace`; имя каталога — только ID, название — только в `metadata.json`.
- Путь записи агента всегда проверяется: внутри `storage_path`, иначе `PathEscape`.
- Условие остановки по последовательным отсутствующим ID — выключено по умолчанию (`stop_on_consecutive_missing: null`).
- Роли: `viewer`, `operator`, `administrator`. TLS для UI и API, секреты вне кода (файлы `/run/secrets/*` или env), маскирование секретов в логах, защита от CSRF/XSS/инъекций, агент без root.
- Время везде UTC (`timestamptz`); сроки аренды считаются только временем БД координатора.
- Запись журнала: время, уровень, компонент, job_id, worker_id, chunk_id, item_id, операция, результат, код ошибки, сообщение. Запрещено логировать ключи, пароли, токены, cookie, строки подключения с секретами.
- Таблицы (все): `users, roles, user_roles, workers, worker_metrics, jobs, job_workers, range_chunks, items, media_metadata, downloads, files, events, audit_log`. Уникальные: `items(job_id, external_id)`, `range_chunks(job_id, range_start, range_end)`, `files(download_id, storage_path)`. Поля блока: `id, job_id, range_start, range_end, next_id, status, leased_by, lease_expires_at, attempt, created_at, updated_at`.
- API (минимум, пути дословно): `POST/GET /api/jobs`, `GET /api/jobs/{jobId}`, `POST /api/jobs/{jobId}/{start|pause|resume|stop}`, `GET /api/jobs/{jobId}/items`, `GET /api/jobs/{jobId}/events`, `POST /api/workers/register`, `POST /api/workers/{workerId}/{heartbeat|lease|progress|complete|fail}`, `GET /api/workers`, `GET /api/workers/{workerId}`, `PATCH /api/workers/{workerId}`, `GET /api/workers/{workerId}/metrics`. Версионирование: заголовок `X-Agent-Api: 1`, обратная совместимость в пределах мажорной версии.
- Целевые показатели: ≥ 3 рабочих сервера, ≥ 100 параллельных операций, метрики в UI обновляются ≤ 5 с.

## Review Focus

Входы и условия, которые спека подразумевает, но задачи напрямую не описывают (тест на каждый — в указанной задаче):

1. **Устаревший агент после потери аренды** присылает `complete`/`progress` по блоку, уже выданному другому (fencing): ожидается 409, а его уже подтверждённые `items` не дублируются и не портятся (Task 13, 15).
2. **Редирект на чужой/внутренний хост** (open redirect, `169.254.169.254`, `localhost`): ожидается `failed` с кодом `redirect_blocked`, запрос не выполняется (Task 18).
3. **200 OK, но вёрстка изменилась** и метаданные не разбираются: ожидается `failed` + `parse_error` и алерт при росте доли, а не молчаливый `not_found` (Task 18, 14).
4. **Странный ввод диапазона**: `"[5,3]"`, `"-1"`, `"1e3"`, `" [ 5 , ] "`, `"9223372036854775808"`, `"[,5]"`: ожидается `RangeError` с понятным сообщением либо корректный разбор пробелов (Task 2).
5. **Название материала** с `../`, `\x00`, RTL-символами, 5 000 символов, именем `CON`/`NUL`: каталог не покидает `storage_path`, `metadata.json` сохраняется в UTF-8 (Task 5, 19).

---

## Структура файлов

```
labcrawler/
  pyproject.toml  Makefile  docker-compose.yml  .env.example
  common/lc_common/      ranges.py chunks.py retry.py paths.py states.py progress.py
                         logging.py schemas.py version.py
  coordinator/lc_coordinator/
    app.py config.py db.py models.py security.py secrets.py
    services/  jobs.py leasing.py workers.py balancer.py ingest.py alerts.py
               metrics.py audit.py reaper.py stopconds.py
    api/       auth.py jobs.py workers.py ws_ssh.py
    ssh/       gateway.py policy.py deploy.py
    web/       views.py templates/*.html static/{app.css,htmx.min.js,xterm/*}
    migrations/ (alembic) versions/0001_initial.py
  agent/lc_agent/
    main.py config.py client.py runner.py checker.py ratelimit.py downloader.py
    journal.py sysmetrics.py sources/{base.py,direct.py} parsers/{kinescope.py,generic.py}
  mock/lc_mock/server.py scenarios.py files.py
  tests/{unit,integration,fault,load}/  conftest.py
  deploy/{Dockerfile.coordinator,Dockerfile.agent,Dockerfile.agent-sshd,Dockerfile.mock,compose.demo.yml}
  docs/{architecture.md,api.md,install.md,operator-guide.md,limitations.md,load-report.md,demo-failover.md,diagrams/*.md}
```

Пакеты `lc_common`, `lc_coordinator`, `lc_agent`, `lc_mock` ставятся одним workspace (`pip install -e .[dev]`).

---

### Task 1: Каркас репозитория и тестовая инфраструктура

**Files:** Create `pyproject.toml`, `Makefile`, `docker-compose.yml` (только `postgres`), `tests/conftest.py`, `.env.example`, `.gitignore`.

**Interfaces:**
- Produces: фикстура `pg_url` (читает `TEST_DATABASE_URL`, по умолчанию `postgresql+psycopg://lc:lc@localhost:5433/lc_test`), фикстура `db_session` (чистая схема на тест через `Base.metadata.drop_all/create_all`), `make test|lint|up`.

- [ ] **Step 1:** Тест `tests/unit/test_smoke.py::test_imports` — импортирует `lc_common, lc_coordinator, lc_agent, lc_mock`.
- [ ] **Step 2:** `pytest tests/unit/test_smoke.py -v` → FAIL (`ModuleNotFoundError`).
- [ ] **Step 3:** Создать пустые пакеты и `pyproject.toml` (extras `dev`: pytest, pytest-asyncio, hypothesis, ruff, mypy, locust); `docker-compose.yml` с postgres 16 на порту 5433.
- [ ] **Step 4:** `docker compose up -d postgres && pytest tests/unit/test_smoke.py -v` → PASS.
- [ ] **Step 5:** `git init`; commit `chore: repo scaffold`.

### Task 2: Разбор диапазона (раздел 3)

**Files:** Create `common/lc_common/ranges.py`; Test `tests/unit/test_ranges.py`.

**Interfaces:**
- Produces: `class RangeError(ValueError)`; `@dataclass(frozen=True) class IdRange: start: int; end: int | None` с `is_open` и `count() -> int | None`; `parse_range(text: str | None) -> IdRange`; `range_from_cli(from_: int | None, to: int | None) -> IdRange`. Максимум ID — `2**63 - 1`.

- [ ] **Step 1: Тесты** (параметризованные, с точными значениями):
  `"[5,10]"→(5,10)`, `"7"→(0,7)`, `"[5,]"→(5,None)`, `""→(0,None)`, `None→(0,None)`, `" [ 5 , ] "→(5,None)`, `"0"→(0,0)`, `"[3,3]"→(3,3)`; ошибки: `"[5,3]"`, `"-1"`, `"[-1,4]"`, `"1e3"`, `"abc"`, `"[,5]"`, `"[1,2,3]"`, `"9223372036854775808"`; `range_from_cli(None,None)==(0,None)`, `range_from_cli(5,None)==(5,None)`, `range_from_cli(None,9)==(0,9)`, `range_from_cli(9,5)` → RangeError. `count()` для `(5,10)` = 6, для открытого `None`.
- [ ] **Step 2:** запуск → FAIL.
- [ ] **Step 3:** Реализовать regex-разбор без `eval`, `int()` только для `\d+`; цифры Unicode отвергать (`re.ASCII`).
- [ ] **Step 4:** PASS.
- [ ] **Step 5:** commit `feat(common): range parsing`.

### Task 3: Разбиение на блоки (разделы 6.1, 10)

**Files:** Create `common/lc_common/chunks.py`; Test `tests/unit/test_chunks.py`.

**Interfaces:**
- Consumes: `IdRange`.
- Produces: `next_chunk(r: IdRange, size: int, after: int | None) -> tuple[int, int] | None` (`after` — последний выданный `range_end`, `None` для первого; возвращает `None`, когда конечный диапазон исчерпан); `iter_chunks(r, size)` — генератор для конечного диапазона.

- [ ] **Step 1: Тесты:** конечный `(0,9)`, `size=4` → `[(0,3),(4,7),(8,9)]`; `(5,5)` → `[(5,5)]`; открытый `(100,None)`, `size=1000`: первый `(100,1099)`, затем `(1100,2099)`; `size<=0` → `ValueError`. Hypothesis: для любых `A<=B`, `size` объединение блоков = диапазон, пересечений нет, пропусков нет, число блоков = `ceil(count/size)`.
- [ ] **Step 2–5:** FAIL → реализация → PASS → commit `feat(common): chunk splitting`.

### Task 4: Повторные попытки и Retry-After (разделы 9, 7)

**Files:** Create `common/lc_common/retry.py`; Test `tests/unit/test_retry.py`.

**Interfaces:**
- Produces: `retry_delay(attempt: int, base: float, max_delay: float, rng: random.Random | None = None, jitter_ratio: float = 0.25) -> float`; `parse_retry_after(value: str | None, now: datetime) -> float | None` (секунды или HTTP-date); `classify_status(code: int) -> Literal["ok","not_found","forbidden","rate_limited","retryable","fatal"]`.

- [ ] **Step 1: Тесты:** при `jitter_ratio=0` `retry_delay(0,1,60)==1`, `(3,1,60)==8`, `(10,1,60)==60`; с jitter значение в `[d, d*1.25]`; `parse_retry_after("12",now)==12`, HTTP-date через 30 с → `30`, прошедшая дата → `0`, `"abc"`/`None` → `None`; `classify_status`: 200→ok, 404→not_found, 401/403→forbidden, 429→rate_limited, 500/502/503/504→retryable, 400→fatal.
- [ ] **Step 2–5:** стандартный цикл; commit `feat(common): backoff and status classification`.

### Task 5: Пути и нормализация имён (разделы 8, 14)

**Files:** Create `common/lc_common/paths.py`; Test `tests/unit/test_paths.py`.

**Interfaces:**
- Produces: `class PathEscape(ValueError)`; `id_prefix(i: int) -> str` (`str(i)[:3]`); `item_dir(storage_root: Path, i: int) -> Path` (`root/prefix/id`, проверено); `resolve_inside(root: Path, *parts: str) -> Path` (разрешает симлинки через `Path.resolve`, иначе `PathEscape`); `sanitize_title(title: str, max_len: int = 200) -> str` (для отображения/метаданных: убирает управляющие символы и `\x00`, схлопывает пробелы, обрезает); `safe_extension(mime_or_name: str) -> str` (белый список `mp4, webm, mkv, mov, bin`).

- [ ] **Step 1: Тесты:** `item_dir(Path("/data/videos"),200673499)` оканчивается на `200/200673499`; `id_prefix(5)=="5"`; `resolve_inside(root,"../x")` и абсолютный `"/etc"` → `PathEscape`; симлинк наружу → `PathEscape`; `sanitize_title("a\x00b\u202e"+"x"*5000)` не содержит `\x00`/`\u202e`, длина ≤ 200; `safe_extension("video/mp4")=="mp4"`, `"../../evil.sh"` → `"bin"`.
- [ ] **Step 2–5:** цикл; commit `feat(common): safe paths and names`.

### Task 6: Автоматы состояний (разделы 7, 19)

**Files:** Create `common/lc_common/states.py`; Test `tests/unit/test_states.py`.

**Interfaces:**
- Produces: `class JobState(StrEnum)`, `class ItemStatus(StrEnum)`, `class ChunkStatus(StrEnum)` (`queued, leased, done, failed`); `JOB_TRANSITIONS: dict[tuple[JobState, str], JobState]` с событиями `validated, validation_failed, start, pause, paused_done, resume, stop, stopped_done, finish, fail, restart`; `def apply_event(state: JobState, event: str) -> JobState` (бросает `InvalidTransition`); `TERMINAL = {stopped, completed, failed}`; `ITEM_FINAL = {not_found, completed, skipped, forbidden, failed, cancelled}`.

- [ ] **Step 1: Тесты:** `created -start-> validating`; `validating -validated-> running`; `running -pause-> pausing -paused_done-> paused -resume-> running`; `running -stop-> stopping -stopped_done-> stopped`; `running -finish-> completed`; `completed -start/resume->` → `InvalidTransition`; `completed -restart-> created` (новая попытка); полная таблица: любая пара вне `JOB_TRANSITIONS` → `InvalidTransition`; `len(ItemStatus)==13` и значения совпадают со списком из Global Constraints.
- [ ] **Step 2–5:** цикл; commit `feat(common): state machines`.

### Task 7: Прогресс и ETA (разделы 11.1, 20)

**Files:** Create `common/lc_common/progress.py`; Test `tests/unit/test_progress.py`.

**Interfaces:**
- Produces: `progress_ratio(processed: int, total: int | None) -> float | None`; `eta_seconds(remaining: int | None, rate_per_s: float) -> float | None` (`None` для бесконечного диапазона или нулевой скорости); `class EwmaRate(alpha: float)` с `update(count: int, dt: float)` и `value`.

- [ ] **Step 1: Тесты:** `progress_ratio(50,200)==0.25`; `(0,0)==1.0`; `(5,None) is None`; `eta_seconds(100,10)==10`; `eta_seconds(None,10) is None`; `eta_seconds(100,0) is None`; EWMA сходится к постоянной скорости с допуском 1 %.
- [ ] **Step 2–5:** цикл; commit `feat(common): progress metrics`.

### Task 8: Структурное логирование и маскирование (раздел 15)

**Files:** Create `common/lc_common/logging.py`; Test `tests/unit/test_logging.py`.

**Interfaces:**
- Produces: `configure_logging(component: str, level: str = "INFO") -> None` (JSON, UTC ISO-время); `get_logger(**ctx)` с полями `job_id, worker_id, chunk_id, item_id, op, result, error_code`; `mask_secrets(obj: Any) -> Any` (ключи `password, token, secret, authorization, cookie, ssh_key, private_key, dsn`; значения вида `-----BEGIN ... PRIVATE KEY-----`, `Bearer …`, `postgresql://user:pass@` → `***`).

- [ ] **Step 1: Тесты:** запись в `caplog`/буфер содержит все обязательные поля (отсутствующие — `null`); `mask_secrets({"password":"x","nested":{"token":"y"}})` → везде `"***"`; строка `"postgresql://u:p@h/db"` → `"postgresql://u:***@h/db"`; PEM-ключ внутри сообщения замаскирован; `Cookie: session=abc` замаскирован.
- [ ] **Step 2–5:** цикл; commit `feat(common): structured logging with masking`.

### Task 9: Схема БД и миграции (разделы 5.3, 17)

**Files:** Create `coordinator/lc_coordinator/models.py`, `db.py`, `migrations/` (alembic), `versions/0001_initial.py`; Test `tests/integration/test_schema.py`.

**Interfaces:**
- Produces: SQLAlchemy-модели для всех 14 таблиц (Global Constraints). Дополнительно в `jobs`: `config JSONB`, `state`, `attempt_no`, `next_start BIGINT` (курсор выдачи блоков), `desired_version INT`, `created_by`; в `workers`: `enroll_token_hash`, `token_hash`, `agent_version`, `status`, `last_heartbeat_at`, `desired JSONB`, `config_version INT`; в `items`: `status`, `reason_code`, `attempts`, `chunk_id`, `updated_at`; индексы: `range_chunks(job_id,status,lease_expires_at)`, `items(job_id,status)`, `events(job_id,ts)`, `worker_metrics(worker_id,ts)`. Функции `get_session()`, `init_db(url)`.

- [ ] **Step 1: Тесты:** после `alembic upgrade head` существуют 14 таблиц; дубль `(job_id, external_id)` в `items` → `IntegrityError`; дубль `(job_id, range_start, range_end)` → `IntegrityError`; дубль `(download_id, storage_path)` в `files` → `IntegrityError`; `external_id` принимает `2**63-1`; `alembic downgrade base` затем `upgrade head` проходит.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): schema and migrations`.

### Task 10: Конфигурация задания и серверов (разделы 4, 11.3)

**Files:** Create `coordinator/lc_coordinator/config.py`; Test `tests/unit/test_config.py`.

**Interfaces:**
- Consumes: `parse_range`.
- Produces: pydantic-модели `ServerCfg(name, host, ssh_port=22, ssh_user, auth_method: Literal["key","password_ref"], ssh_key_ref, threads: int | None, storage_path, min_free_space_gb, rate_limit_rps: float | None)`, `JobCfg(range, base_url, allowed_hosts, request_timeout_seconds=20, max_retries=4, global_rate_limit_rps=2.0, download_rate_limit_rps, max_connections, chunk_size=5000, lease_seconds=30, threads_global: int | None, stop_on_consecutive_missing: int | None = None, stop_after_seconds, stop_after_ids, max_id)`; `JobConfig.load_yaml(text)`; `effective_threads(server: ServerCfg, job: JobCfg) -> int` (индивидуальное приоритетнее глобального, иначе ошибка валидации «threads не задан»).

- [ ] **Step 1: Тесты:** пример YAML из спеки (раздел 4) загружается; `effective_threads` для `worker-02` = 16; сервер без `threads` берёт `threads_global`; ни того ни другого → `ValidationError`; `ssh_key` содержит `-----BEGIN` (ключ в конфиге) → ошибка «секреты только по ссылке»; `to < from` → ошибка; `ssh_port=70000` → ошибка; `chunk_size=0` → ошибка; `stop_on_consecutive_missing` по умолчанию `None`.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): job and server config validation`.

### Task 11: Безопасность: пользователи, роли, сессии, секреты, токены агентов (раздел 14)

**Files:** Create `coordinator/lc_coordinator/security.py`, `secrets.py`, `api/auth.py`; Test `tests/integration/test_auth.py`, `tests/unit/test_secrets.py`.

**Interfaces:**
- Produces: `hash_password/verify_password` (argon2id); `require_role(min_role: Role)` — FastAPI-зависимость (иерархия viewer < operator < administrator); сессионные cookie `HttpOnly; Secure; SameSite=Strict`, CSRF-токен (double submit) для всех не-GET из UI; `SecretProvider.get(ref: str) -> str` (`file:/run/secrets/x`, `env:NAME`; значение никогда не логируется, `repr` скрыт); `issue_agent_token(worker_id) -> str` (выдаётся при `register` по одноразовому enrollment-токену, в БД хранится SHA-256 хэш), `rotate_agent_token`, `rotate_enrollment_token`; зависимость `current_worker` (Bearer + проверка `X-Agent-Api`); лимит попыток входа (5/мин/IP).

- [ ] **Step 1: Тесты:** viewer получает 403 на `POST /api/jobs`; operator — 200, но 403 на `/ws/ssh`; admin — всё; запрос без CSRF-токена из сессии → 403; регистрация с повторно использованным enrollment-токеном → 401; токен агента A не открывает `/api/workers/B/lease` (403); после `rotate_agent_token` старый токен → 401; `SecretProvider.get("file:...")` читает файл, `str(secret_obj)` не содержит значения; шестая неверная попытка входа → 429; ответ `/api/workers` не содержит `token_hash`/ключей (критерий 15).
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): auth, roles, csrf, secrets, agent tokens`.

### Task 12: Сервис заданий и жизненный цикл (разделы 5.1, 11.3, 16, 19)

**Files:** Create `coordinator/lc_coordinator/services/jobs.py`, `services/audit.py`, `api/jobs.py`; Test `tests/integration/test_jobs_api.py`.

**Interfaces:**
- Consumes: `JobCfg`, `apply_event`, `require_role`.
- Produces: `JobService.create(cfg: JobCfg, user) -> Job`; `.start/.pause/.resume/.stop/.restart(job_id, user)` (операторская роль, запись в `audit_log` и `events`); `.update_live(job_id, threads: dict[str,int] | None, rate_limits: dict | None)` — увеличивает `desired_version` и записывает `desired` каждому воркеру (меняется без остановки); API-маршруты из Global Constraints; `GET /api/jobs/{id}/items` с фильтрами `status, worker, from_id, to_id, q, limit, offset` и `format=csv|json`; `POST /api/jobs/{id}/retry-failed` (возвращает `failed`/`retry_wait` элементы в `pending`).

- [ ] **Step 1: Тесты:** `POST /api/jobs` с валидным конфигом → 201, состояние `created`; `start` → `running` (через `validating`); `pause` на `running` → `pausing`, после отсутствия арендованных блоков → `paused`; `resume` → `running`; `stop` → `stopping` → `stopped`; `start` у `completed` → 409; каждая операция создаёт запись `audit_log` с `user_id`; невалидный диапазон → 422; `PATCH` потоков увеличивает `desired_version`; `retry-failed` меняет статусы только у `failed`; экспорт CSV содержит заголовок и корректное экранирование запятых/кавычек в названии.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): job lifecycle and api`.

### Task 13: Выдача и аренда блоков (разделы 6.1, 6.2, 16, критерии 3, 6)

**Files:** Create `coordinator/lc_coordinator/services/leasing.py`; extend `api/workers.py` (`lease`, `progress`, `complete`, `fail`); Test `tests/integration/test_leasing.py`.

**Interfaces:**
- Consumes: `next_chunk`, `Job.next_start`, `Balancer.can_lease` (Task 14, до готовности — заглушка `AlwaysAllow`).
- Produces: `LeasingService.lease(worker_id: UUID, now: datetime | None = None) -> LeasedChunk | None` где `LeasedChunk(chunk_id, job_id, range_start, range_end, next_id, attempt, lease_expires_at, base_url, desired)`; `renew(chunk_id, worker_id, attempt)`; `checkpoint(chunk_id, worker_id, attempt, next_id)`; `complete(chunk_id, worker_id, attempt)`; `fail(chunk_id, worker_id, attempt, error_code)`; `reap_expired() -> int` (просроченные `leased` → `queued`, `attempt += 1`, `leased_by = NULL`); исключения `StaleLease` → HTTP 409.
Алгоритм `lease`: одна транзакция; сначала `SELECT … WHERE status='queued' OR (status='leased' AND lease_expires_at < now()) ORDER BY range_start FOR UPDATE SKIP LOCKED LIMIT 1`; иначе под `SELECT … FROM jobs FOR UPDATE` вычисляется следующий блок от `next_start` и вставляется; `lease_expires_at = db now() + lease_seconds`. Задание не в `running` ⇒ `None` (мягкая пауза). Конечное задание без блоков и без активных аренд ⇒ событие `finish`.

- [ ] **Step 1: Тесты:** 20 параллельных потоков по 10 воркеров на конечном диапазоне `(0,99999)`, `chunk_size=1000` ⇒ каждый блок выдан ровно одному воркеру, объединение = диапазон, без дублей (критерий 3); пауза ⇒ `lease()` вернёт `None` (мягкая пауза, п. 11.3); просроченная аренда (`now` сдвинуто на +31 с) ⇒ тот же блок выдаётся другому воркеру с `attempt=2`, `next_id` сохранён (продолжение не с начала); **fencing:** старый воркер вызывает `complete` с `attempt=1` ⇒ `StaleLease`, состояние блока не меняется (Review Focus 1); `checkpoint` не уменьшает `next_id`; открытый диапазон ⇒ блоки создаются бесконечно по мере `lease`; `renew` продлевает на `lease_seconds` от времени БД.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): atomic chunk leasing`.

### Task 14: Воркеры, heartbeat, балансировка, алерты (разделы 5.1, 6.3, 12, критерий 9)

**Files:** Create `services/workers.py`, `services/balancer.py`, `services/alerts.py`, `services/metrics.py`; extend `api/workers.py`; Test `tests/unit/test_balancer.py`, `tests/integration/test_workers_api.py`.

**Interfaces:**
- Produces: `register(req: RegisterReq, enroll_token) -> RegisterResp(worker_id, token, heartbeat_interval=5, lease_seconds=30)`; `heartbeat(worker_id, body: HeartbeatReq) -> HeartbeatResp(desired: DesiredConfig, commands: list[str], config_version: int)` (тело: ресурсы, активные проверки/загрузки, текущие загрузки с прогрессом, `agent_version`; ответ содержит новые потоки/лимиты/`cancel`); `@dataclass class WorkerSnapshot(free_threads, avg_rate, cpu, ram, free_disk_gb, min_free_gb, active_downloads, errors_last_interval, disk_io, net_bps)`; `Balancer.can_lease(s: WorkerSnapshot) -> Decision(allowed: bool, reason: str)`. Правила: нет свободных потоков → `no_threads`; `free_disk_gb < min_free_gb` → `low_disk` (критерий 9); `cpu > 90` или `ram > 90` → `overloaded`; доля ошибок > 50 % → `error_storm`. `AlertEngine.evaluate(now)` создаёт `events(level='alert')`: `worker_down` (нет heartbeat > 2×интервала), `heartbeat_lost`, `low_disk`, `high_cpu_ram`, `error_rate`, `many_429`, `job_stalled`, `speed_drop` (< 30 % от средней за 5 мин), `agent_version_mismatch`, `parse_error_rate` — без дублирования активного алерта. Метрики пишутся в `worker_metrics` (все пункты раздела 12).

- [ ] **Step 1: Тесты:** таблица `can_lease` (по строке на каждое правило + «всё хорошо»); `register` создаёт воркер и токен; heartbeat обновляет `last_heartbeat_at` и возвращает изменения `desired` (после `PATCH` потоков `config_version` растёт); воркер без heartbeat 11 с получает `worker_down`; повтор оценки не создаёт второй открытый алерт; `lease` для воркера с `low_disk` возвращает 204 и событие `lease_denied: low_disk`; версия агента `0.9` при координаторе `1.x` ⇒ `agent_version_mismatch`; `PATCH /api/workers/{id}` отключает сервер (`status='disabled'`) — новых блоков не получает, но может завершить текущие.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): workers, balancer, alerts`.

### Task 15: Идемпотентное сохранение результатов (разделы 7, 8, 13, критерий 5)

**Files:** Create `services/ingest.py`; extend `api/workers.py` (`progress`); Test `tests/integration/test_ingest.py`.

**Interfaces:**
- Consumes: `LeasingService.checkpoint`.
- Produces: `IngestService.save_progress(worker_id, chunk_id, attempt, batch: list[ItemResult], next_id: int, metrics: dict)`; `ItemResult(external_id, status, reason_code, http_status, title, source_url, download_url, mime, size, checksum, local_path, discovered_at, downloaded_at, attempts)`. Реализация: `INSERT … ON CONFLICT (job_id, external_id) DO UPDATE` с правилом «статус не откатывается» (`completed` не заменяется на более ранний; приоритет `ITEM_FINAL`); `media_metadata`/`downloads`/`files` — upsert по естественным ключам; `files.storage_path` проверяется `resolve_inside` относительно `storage_path` воркера (иначе 422 и событие `path_rejected`); транзакция коммитит `items` и `next_id` атомарно.

- [ ] **Step 1: Тесты:** повторная отправка того же батча 3 раза ⇒ ровно одна запись `items`/`downloads`/`files` на ID (критерий 5); `completed` затем запоздавший `found` ⇒ остаётся `completed`; путь `../../etc/passwd` ⇒ 422, строка не создана; `save_progress` от устаревшего `attempt` ⇒ `StaleLease`, при этом ранее сохранённые `items` не изменились (Review Focus 1); если вставка `items` падает, `next_id` не сдвигается (атомарность).
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): idempotent result ingestion`.

### Task 16: Управляемый mock-сервис (разделы 20, 23)

**Files:** Create `mock/lc_mock/server.py`, `scenarios.py`, `files.py`; Test `tests/integration/test_mock.py`.

**Interfaces:**
- Produces: ASGI-приложение (`uvicorn lc_mock.server:app`). Публичные маршруты: `GET /{id}` — 301 не нужен; повторяет формат kinescope: для «существующего» ID отвечает 308 на `/{shortcode}` → 200 HTML, содержащий `<script>var playerOptions = {...};</script>` и `<script type="application/ld+json">` как на настоящем сайте, плюс расширение `download` в JSON: `{"download_allowed": bool, "download_url": str | null, "mime": str, "size": int}` (только у mock); `GET /files/{id}.mp4` с поддержкой `Range`/`Accept-Ranges`/`ETag`. Админ-API: `POST /_admin/rules` (`{"match": {"ids": [a,b] | "mod": [m, r]}, "action": "200|404|403|429|500|delay|drop|slow_body", "params": {...}}`), `POST /_admin/reset`, `GET /_admin/stats` (счётчики запросов по статусам и по времени — для проверки снижения rps), `POST /_admin/rate_limit` (`{"rps": N, "retry_after": S}` — генерирует 429), `POST /_admin/files` (размеры файлов, возможность отключить Range, оборвать на N байтах). Детерминированность: поведение по ID задаётся только правилами; по умолчанию `id % 10 == 0` найден и разрешён, `id % 10 == 5` найден, но `download_allowed=false`, `id % 17 == 0` → 403, остальные 404.

- [ ] **Step 1: Тесты:** правило `ids [10,10] action 200` отдаёт редирект и страницу, парсимой `playerOptions`; `Range: bytes=5-` → 206 с корректным `Content-Range`; `/_admin/rate_limit rps=1` при 5 быстрых запросах ⇒ хотя бы один 429 с `Retry-After`; `drop` рвёт соединение посередине тела (клиент получает `RemoteProtocolError`); `reset` сбрасывает правила и счётчики.
- [ ] **Step 2–5:** цикл; commit `feat(mock): controllable kinescope-like service`.

### Task 17: Ограничение частоты агента (раздел 9, критерий 13)

**Files:** Create `agent/lc_agent/ratelimit.py`; Test `tests/unit/test_ratelimit.py`.

**Interfaces:**
- Produces: `TokenBucket(rate: float, burst: float, clock=time.monotonic)` с `async acquire()` и `set_rate(r)`; `AdaptiveLimiter(base_rate, min_rate, window_s=30, clock)` — AIMD: `record(status: int)`; если доля 429/5xx в окне > 10 %, ставка `×0.5` (не ниже `min_rate`), каждые `window_s` без ошибок `+10 %` до `base_rate`; `Retry-After` ⇒ пауза всего лимитера `pause_until(ts)`; `Limiters(check: AdaptiveLimiter, download: AdaptiveLimiter, conn_sem: asyncio.Semaphore)`. Глобальный лимит из `desired` агент делит так: `rate = global_rps × (threads_i / Σthreads)` (приходит готовым в `desired.rate_share`), а повышение потоков не меняет `rate`.

- [ ] **Step 1: Тесты (поддельные часы):** `TokenBucket(10,10)` пропускает 10 запросов сразу и 11-й ждёт ~0.1 с; серия из 20 ответов 429 снижает ставку с 10 до ≤ 5 за одно окно; через 3 окна без ошибок ставка вернулась к 10; `pause_until` блокирует `acquire` до указанного момента; изменение числа потоков с 8 до 64 не меняет `check.rate` (критерий: рост потоков не отключает лимит).
- [ ] **Step 2–5:** цикл; commit `feat(agent): adaptive rate limiting`.

### Task 18: Проверка идентификатора, парсер kinescope, решение о скачивании (раздел 7)

**Files:** Create `agent/lc_agent/checker.py`, `parsers/kinescope.py`, `parsers/generic.py`, `sources/base.py`, `sources/direct.py`; Test `tests/unit/test_parser_kinescope.py`, `tests/unit/test_checker.py`, fixtures `tests/fixtures/kinescope_page.html` (сохранённая страница 200673499 без персональных данных), `kinescope_404.txt`.

**Interfaces:**
- Consumes: `classify_status`, `retry_delay`, `Limiters`.
- Produces: `parse_page(html: str) -> PageMeta(title, video_uuid, shortcode_url, duration_s, poster_url, qualities: list[int], hls_url: str | None, direct_url: str | None, download_allowed: bool, mime: str | None, size: int | None)` — разбор `playerOptions` (JSON внутри `<script>`), JSON-LD и `<title>`; `download_allowed=True` **только** при явном `direct_url` + флаге разрешения; HLS-ссылка сохраняется как метаданные, но не даёт права скачивать; `ParseError`. `async def check_id(client: httpx.AsyncClient, base_url: str, i: int, cfg: CheckCfg, limiters: Limiters) -> ItemResult` (шаги раздела 7: URL → запрос с таймаутом → статус → классификация → метаданные → решение), где `follow_redirects=False`, вручную до 5 редиректов, каждый хост проверяется по `allowed_hosts` (`redirect_blocked`). `DownloadSource` протокол: `resolve(meta: PageMeta) -> DownloadPlan | None`; `DirectFileSource` возвращает план только при `download_allowed`; решение: 404→`not_found`; 401/403→`forbidden`; 429→`rate_limited` (+ `Retry-After`); 5xx/таймаут/обрыв→`retry_wait` (после `max_retries` → `failed`, `reason_code='retries_exhausted'`); 200 + разбор не удался→`failed`/`parse_error`; 200, нет разрешения→`skipped`/`download_not_allowed`; MIME не `video/*`→`skipped`/`bad_mime`; размер 0→`skipped`/`empty`; всё хорошо→`found` → `download_queued`.

- [ ] **Step 1: Тесты:** фикстура страницы ⇒ `title`, `video_uuid=b4d84162-…`, `duration_s≈6374.3`, `qualities==[360,480,720]`, `download_allowed False`, `hls_url` заполнен; `check_id` на ID из страницы без прямой ссылки ⇒ `skipped/download_not_allowed` (статус на реальном формате, критерий 16); mock-ID с разрешением ⇒ `download_queued`; 404 ⇒ `not_found`; 403 ⇒ `forbidden` и **ровно один** запрос (нет повторов/обходов); 429 с `Retry-After: 7` ⇒ `rate_limited`, `retry_after==7`; 503 ×5 ⇒ `retry_wait` ×4 затем `failed`; редирект на `http://169.254.169.254/` и на `localhost` ⇒ `failed/redirect_blocked`, второй запрос не выполняется (Review Focus 2); 200 со сломанной вёрсткой ⇒ `failed/parse_error` (Review Focus 3); бесконечный редирект ⇒ `failed/too_many_redirects`.
- [ ] **Step 2–5:** цикл; commit `feat(agent): id checking and download decision`.

### Task 19: Загрузчик файлов (раздел 8, критерии 8, 9)

**Files:** Create `agent/lc_agent/downloader.py`, `journal.py`; Test `tests/integration/test_downloader.py`.

**Interfaces:**
- Consumes: `item_dir`, `resolve_inside`, `safe_extension`, `Limiters.download`, mock.
- Produces: `class Journal(path: Path)` — локальный SQLite-журнал незавершённых загрузок (`id, url, part_path, expected_size, etag, sha256_state?, status`), `Journal.pending() -> list[JournalEntry]`; `async def download(plan: DownloadPlan, dest_root: Path, item_id: int, meta: dict, *, client, limiter, min_free_gb: float, on_progress: Callable[[int,int|None],None], cancel: asyncio.Event) -> DownloadResult(path, size, mime, sha256)`. Поведение: проверка свободного места до старта (`free < size + min_free_gb` ⇒ `DiskLow`) и во время записи; запись в `video.{ext}.part`; `Range`-докачка при наличии `.part` и `Accept-Ranges: bytes` + совпадающий `ETag` (иначе `.part` удаляется, старт заново); контроль итогового размера и SHA-256; `os.replace` в `video.{ext}`; `metadata.json` пишется атомарно (UTF-8, полный заголовок); при `cancel` — остановка с сохранением `.part` и записью в журнал; повреждённый `.part` (размер > ожидаемого или checksum не сошёлся) ⇒ удаление и один повтор.

- [ ] **Step 1: Тесты (mock):** полная загрузка 5 МБ ⇒ итоговый файл + `metadata.json`, SHA-256 совпадает с эталоном, `.part` отсутствует; обрыв на 2 МБ (mock `drop`) ⇒ повтор докачивает с `Range: bytes=2097152-` и итоговый файл идентичен (критерий 8); mock без `Accept-Ranges` ⇒ `.part` удаляется, загрузка с нуля; `min_free_gb` больше свободного ⇒ `DiskLow`, файлы не созданы (критерий 9); подмена ETag между попытками ⇒ загрузка с нуля; повреждённый `.part` ⇒ удалён и перекачан; название `"../../x\x00"*100` ⇒ каталог `…/{prefix}/{id}/`, `metadata.json` содержит исходное название (Review Focus 5); `cancel` на середине ⇒ `.part` остаётся, запись в журнале `status=paused`; после «рестарта» (`Journal.pending()`) загрузка продолжается.
- [ ] **Step 2–5:** цикл; commit `feat(agent): resumable verified downloader`.

### Task 20: Системные метрики агента (раздел 12)

**Files:** Create `agent/lc_agent/sysmetrics.py`; Test `tests/unit/test_sysmetrics.py`.

**Interfaces:**
- Produces: `collect(storage_path: Path, prev: SysSample | None) -> SysSample` — CPU %, load average (Windows: аппроксимация), RAM/swap, диск total/free, дисковые IO (байт/с, операции/с), сеть in/out (байт/с), число открытых файлов процесса, число соединений, uptime агента; `SysSample.to_dict()` ключи совпадают с `HeartbeatReq.resources`.

- [ ] **Step 1: Тесты:** два последовательных замера дают неотрицательные скорости; `free_gb ≤ total_gb`; все ключи присутствуют; при мок-`psutil` без `getloadavg` значение — `None`, без исключения.
- [ ] **Step 2–5:** цикл; commit `feat(agent): system metrics`.

### Task 21: Рабочий цикл агента (разделы 5.2, 6, 13, критерии 3, 4, 6, 8)

**Files:** Create `agent/lc_agent/main.py`, `config.py`, `client.py`, `runner.py`; Test `tests/integration/test_agent_runner.py`.

**Interfaces:**
- Consumes: всё из Tasks 17–20, API координатора.
- Produces: `CoordinatorClient` (httpx, Bearer, повторы с backoff, `X-Agent-Api: 1`, проверка TLS-сертификата/пина из конфига); `AgentRunner.run()`: регистрация (однократно, токен сохраняется в `~/.lc_agent/state.json` с правами 0600), параллельные циклы `heartbeat_loop` (5 с; применяет `desired`: потоки меняются на лету через resize пула — `asyncio.Semaphore`+воркеры, лимиты, `commands`), `lease_loop` (берёт блок, когда есть свободные потоки; `204` ⇒ ждёт 2 с), `process_chunk` (пул из `threads` задач, `check_id` для ID от `next_id`, батчи по 50 ID → `progress` с `next_id`; загрузки идут в отдельной очереди с собственным семафором; продление аренды каждые `lease/3`), `complete`/`fail`. Корректная остановка: SIGTERM ⇒ `cancel`, дожидается чекпоинта, `fail(code='shutdown')` не нужен — блок возвращается по истечению аренды либо явным `release`. Старт: `Journal.pending()` ⇒ докачка незавершённых загрузок. Любое сообщение координатора с `StaleLease` ⇒ агент бросает блок и берёт новый.

- [ ] **Step 1: Тесты (реальный координатор + mock + Postgres, процессы в одном `pytest`):** 3 агента с потоками 2/4/8 обрабатывают диапазон `(0,3999)`, `chunk_size=200` ⇒ каждый ID имеет итоговый статус, у `threads=8` блоков больше, чем у `threads=2` (динамическое распределение, критерий 3); `PATCH` потоков 2→6 на лету ⇒ через ≤ 10 с heartbeat ответ применён и `active_threads` вырос без перезапуска (критерий 4); принудительное убийство агента (`task.cancel` без `fail`) ⇒ блок вернулся и обработан другим (критерий 6); повторный запуск убитого агента подхватывает `.part` из журнала (критерий 8); 429-шторм на mock (`rps=1`, `Retry-After=2`) ⇒ суммарный rps к mock падает не менее чем вдвое за 30 с (критерий 13); `desired.rate_share` соблюдается при 64 потоках.
- [ ] **Step 2–5:** цикл; commit `feat(agent): runner, heartbeat, lease loop`.

### Task 22: Фоновые процессы координатора и восстановление (разделы 5.1, 10, 13, критерий 7)

**Files:** Create `services/reaper.py`, `services/stopconds.py`; modify `app.py` (lifespan: запуск циклов `reaper` 5 с, `alerts` 10 с, `metrics_rollup` 5 с, `job_watch` 5 с); Test `tests/integration/test_recovery.py`, `tests/unit/test_stopconds.py`.

**Interfaces:**
- Produces: `StopConditions.evaluate(job, stats, now) -> str | None` — причины: `user_stop`, `max_id_reached`, `time_limit`, `ids_limit`, `consecutive_missing` (только если задан), `no_healthy_workers` (нет heartbeat ни у одного `enabled` воркера дольше 60 с), `config_error`; `on_startup()` — загрузка состояния из БД: задания `running` остаются `running`, просроченные аренды возвращаются, `pausing/stopping` дорабатываются; `degraded` режим при недоступной БД (эндпоинты агента отвечают 503 + `Retry-After: 5`, агенты ждут и повторяют, ничего не теряя).

- [ ] **Step 1: Тесты:** unit — `consecutive_missing=None` не срабатывает при 10⁶ подряд `not_found` (по умолчанию выключено, раздел 10); при `=100` срабатывает на 100-м; `time_limit` и `ids_limit` для открытого диапазона завершают задание в `completed` с причиной; интеграция — «рестарт координатора»: остановить приложение посреди задания, поднять заново ⇒ состояние, счётчики и курсор `next_start` восстановлены, ранее подтверждённые `items` не обработаны повторно (критерий 7); рестарт Postgres на 10 с ⇒ агенты получают 503, после возврата продолжают без потерь; повтор всех батчей после рестарта не создаёт дублей.
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): background loops and recovery`.

### Task 23: Веб-интерфейс (раздел 11, критерий 10, 11)

**Files:** Create `coordinator/lc_coordinator/web/views.py`, `templates/{base,login,dashboard,jobs,job_detail,workers,worker_detail,items,logs,audit}.html`, `static/app.css`, `static/htmx.min.js`; Test `tests/integration/test_web.py`, `tests/e2e/test_ui_smoke.py` (Playwright, опционально через браузерную панель).

**Interfaces:**
- Consumes: сервисы заданий/воркеров/метрик.
- Produces: страницы и HTMX-фрагменты (`hx-trigger="every 3s"`): **dashboard** — состояние, диапазон, прогресс-бар, обработано/найдено/загружено/ошибки, текущая и средняя скорость обработки и загрузки, объём данных, ETA (для открытого — «неопределённо»), активные серверы и потоки; **workers** и **worker_detail** — все поля п. 11.2 (имя/адрес, состояние, версия, heartbeat, текущий блок, потоки, активные проверки/загрузки, ID+название+прогресс+скорость каждого файла, CPU/load, RAM, диск, сеть, IO, ошибки, uptime) и графики за 15 мин (SVG sparkline); **jobs** — создание формой (с валидацией и подсказкой формата диапазона), кнопки Запуск/Пауза/Остановить/Возобновить/Перезапуск, изменение потоков и лимитов, добавление и отключение сервера, повтор ошибочных; **items** — фильтры и экспорт CSV/JSON; **logs** — поиск по заданию, серверу, ID, статусу, интервалу; **audit** — только administrator. Адаптивная вёрстка (≥ 360 px), CSP без inline-скриптов, автоэкранирование Jinja2, CSRF-токен во всех POST.

- [ ] **Step 1: Тесты:** `GET /` у viewer — 200, содержит блоки метрик; фрагмент `/ui/fragments/dashboard` содержит `data-eta="indeterminate"` для открытого диапазона; название материала `<script>alert(1)</script>` отображается экранированным (XSS); POST без CSRF ⇒ 403; `/audit` у operator ⇒ 403; обновление: после изменения данных фрагмент отражает их при следующем запросе, `hx-trigger` ≤ 5 s (проверка атрибута); при viewport 375 px нет горизонтальной прокрутки (Playwright).
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): web ui`.

### Task 24: SSH-шлюз и развёртывание агента по SSH (разделы 4, 5.1, 11.4, критерий 14)

**Files:** Create `ssh/gateway.py`, `ssh/policy.py`, `ssh/deploy.py`, `api/ws_ssh.py`; Test `tests/integration/test_ssh_gateway.py` (контейнер `Dockerfile.agent-sshd`), `tests/unit/test_ssh_policy.py`.

**Interfaces:**
- Consumes: `SecretProvider`, `require_role(administrator)`, `audit`.
- Produces: `WS /ws/ssh/{worker_id}` — secure WebSocket (только за TLS), шлюз открывает SSH из серверной части через `asyncssh` с ключом из менеджера секретов; браузер ключей не видит; сессия короткоживущая (по умолчанию 15 мин) и закрывается после 5 мин бездействия; все введённые команды и события открытия/закрытия пишутся в `audit_log` (без секретов); `CommandPolicy.check(line: str, role) -> Decision` блокирует `rm -rf /`, `mkfs*`, `dd of=/dev/*`, `shutdown|reboot|halt`, `chmod -R 777 /`, `:(){`, запись в `/etc` и в `authorized_keys`, передачу секретов (`cat …id_rsa`, `/run/secrets`), с понятным сообщением, остальное разрешает; проверка по буферу строки до Enter; `deploy.install_or_update_agent(worker, version)` — по SSH загружает wheel, ставит в venv, создаёт systemd-unit пользователя без root, запускает/перезапускает, проверяет `agent_version` через heartbeat; `check_reachable(worker) -> ReachResult`.

- [ ] **Step 1: Тесты:** unit `CommandPolicy`: перечисленные опасные строки блокируются, `ls -la`, `df -h`, `tail -n 100 /var/log/agent.log` разрешены; интеграционные: operator на `/ws/ssh` ⇒ 403, admin ⇒ подключение к контейнеру `sshd`, `echo hi` возвращает `hi`; пробное `rm -rf /` ⇒ блокировка и запись в `audit_log`; после 5 мин простоя (ускоренные часы) соединение закрыто; в `audit_log`, логах и ответе API нет приватного ключа и пароля (grep по дампу); `install_or_update_agent` на контейнер ⇒ агент стартует, версия отображается в `/api/workers`; `check_reachable` с неверным портом ⇒ `unreachable` без зависания (тайм-аут 5 с).
- [ ] **Step 2–5:** цикл; commit `feat(coordinator): ssh gateway and agent deploy`.

### Task 25: Развёртывание, TLS и эксплуатационные файлы (разделы 14, 18, 22)

**Files:** Create `deploy/Dockerfile.*`, `deploy/compose.demo.yml`, `deploy/caddy/Caddyfile` (TLS), `deploy/systemd/lc-agent.service`, `docs/install.md`, `docs/operator-guide.md`; Test `tests/integration/test_compose_smoke.py` (помечен `-m docker`).

**Interfaces:**
- Produces: `docker compose -f deploy/compose.demo.yml up` поднимает Postgres, координатор (за TLS-прокси с самоподписанным сертификатом для демо), mock, три агента-контейнера (потоки 4/8/16) с `sshd`; секреты монтируются из `./secrets/` в `/run/secrets`; агенты запускаются не от root; `docs/install.md` — установка, обновление (`alembic upgrade head`, выкатка новой версии агента через UI/`deploy`), ротация ключей и токенов (`rotate-tokens` CLI).

- [ ] **Step 1: Тест:** `make demo-up` ⇒ `GET https://localhost:8443/api/health` (с самоподписанным CA) → 200, `GET /api/workers` показывает 3 воркера `online` за ≤ 30 с; контейнеры агентов выполняются под uid ≠ 0 (`docker exec … id -u`); HTTP на порту 80 редиректит на HTTPS.
- [ ] **Step 2–5:** цикл; commit `feat(deploy): compose stack, tls, install docs`.

### Task 26: Интеграционные тесты по списку раздела 20

**Files:** Create/extend `tests/integration/test_*.py` до полного покрытия: регистрация агента; выдача блока; продление аренды; возврат блока после отказа; сохранение результата; продолжение загрузки; повторная отправка результата; восстановление координатора.

- [ ] **Step 1:** Для каждого пункта убедиться, что есть тест с именем `test_<пункт>` в `tests/integration/` (таблица в `docs/test-matrix.md`: пункт спеки → файл::тест). Недостающие дописать.
- [ ] **Step 2:** `pytest tests/unit tests/integration -v` ⇒ все PASS, нет `skip` без причины.
- [ ] **Step 3:** commit `test: integration matrix for section 20`.

### Task 27: Тесты отказоустойчивости (раздел 13, 20)

**Files:** Create `tests/fault/test_faults.py`, `tests/fault/helpers.py` (управление процессами агентов и сервисами через `subprocess`/docker).

- [ ] **Step 1: Сценарии (по одному тесту):** принудительное завершение агента (SIGKILL) ⇒ блок передан другому не позднее `2×5+30+5 = 45` с; обрыв сети (блокировка порта координатора на 20 с) ⇒ агент ждёт и продолжает, нет дублей; переполнение диска (tmpfs 20 МБ, `min_free_gb` выставлен) ⇒ воркер перестаёт получать блоки, алерт `low_disk`, после освобождения возобновляет; перезапуск БД ⇒ нет потерь подтверждённого прогресса; перезапуск координатора ⇒ восстановление (Task 22); повреждение `.part` (обрезка/мусор) ⇒ перекачка; истечение аренды во время обработки (замораживание агента `SIGSTOP`, затем `SIGCONT`) ⇒ он получает `409`, бросает блок, не портит данные новых владельцев; дублирование сообщений ⇒ нет дубликатов; изменение IP (смена адреса воркера в `PATCH` и новый heartbeat с другого адреса) ⇒ воркер остаётся тем же по токену.
- [ ] **Step 2:** `pytest tests/fault -v -m fault` ⇒ PASS.
- [ ] **Step 3:** commit `test: fault tolerance suite`.

### Task 28: Нагрузочные тесты и отчёт (разделы 18, 20, 22)

**Files:** Create `tests/load/locustfile.py` (имитация десятков агентов по API), `tests/load/run_load.py` (реальные агенты), `docs/load-report.md`.

- [ ] **Step 1: Сценарии:** 10⁶ ID в диапазоне; 30 имитируемых агентов; 100+ параллельных операций (3 агента × 40 потоков); медленные ответы (`delay 2s`); 99 % отсутствующих ID; лимитирующий mock (429); 10 одновременных загрузок по 500 МБ (mock-генератор без хранения).
- [ ] **Step 2:** Запуск, сбор: ID/с, p95 `lease`, p95 `progress`, пик памяти координатора и агента, задержка обновления UI (< 5 с), корректность итога (`count(items) == count(range)`, нет дублей).
- [ ] **Step 3:** Заполнить `docs/load-report.md` реальными цифрами и ограничениями; commit `docs: load test report`.

### Task 29: Документация, диаграммы, демо (разделы 22, 23)

**Files:** Create `docs/architecture.md`, `docs/api.md` (+ экспорт OpenAPI `docs/openapi.json`), `docs/limitations.md`, `docs/demo-failover.md`, `docs/diagrams/{components,lease-sequence,job-states}.md` (Mermaid), `scripts/demo.sh` (14 шагов).

- [ ] **Step 1:** Диаграмма компонентов, диаграмма последовательности выдачи блока (lease → renew → progress → complete / expiry → reassign), диаграмма состояний задания (из `JOB_TRANSITIONS`, проверка генератором `scripts/gen_state_diagram.py`).
- [ ] **Step 2:** `scripts/demo.sh` автоматизирует сценарий раздела 23 (пункты 1–14) с проверками (`curl`/`psql`), печатает PASS/FAIL по шагам; `docs/demo-failover.md` — пошаговое описание отказа одного сервера со скриншотами.
- [ ] **Step 3:** `docs/limitations.md`: HLS не реализован намеренно; проверка скачивания на реальном сервисе всегда `skipped/download_not_allowed`, пока нет прямой ссылки; зависимость от формата страницы; известные проблемы по итогам нагрузочных тестов.
- [ ] **Step 4:** прогнать `scripts/demo.sh` целиком ⇒ все 14 шагов PASS; commit `docs: architecture, api, demo, limitations`.

---

## Трассировка требований

| Раздел спеки | Задачи |
|---|---|
| 1–2 Цель, компоненты | 9, 12–24 |
| 3 Диапазоны | 2, 3, 12 |
| 4 Входные параметры | 10, 12, 23 |
| 5.1 Координатор | 12–15, 22 |
| 5.2 Агент | 17–21 |
| 5.3 БД | 9, 15 |
| 6 Блоки, аренда, балансировка | 3, 13, 14 |
| 7 Проверка ID, статусы | 4, 6, 18 |
| 8 Загрузка и хранение | 5, 19 |
| 9 Ограничения запросов | 4, 17 |
| 10 Бесконечный диапазон | 3, 13, 22 |
| 11 Веб-интерфейс, SSH | 12, 23, 24 |
| 12 Мониторинг, алерты | 14, 20 |
| 13 Отказоустойчивость | 13, 19, 21, 22, 27 |
| 14 Безопасность | 5, 11, 24, 25 |
| 15 Журналы | 8, 14, 23 |
| 16 API | 11–15 |
| 17 Модель данных | 9 |
| 18 Нефункциональные | 25, 28 |
| 19 Состояния задания | 6, 12 |
| 20 Тесты | 2–7, 26–28 |
| 21 Критерии приёмки | см. ниже |
| 22 Материалы | 25, 28, 29 |
| 23 Сценарий демо | 29 |
| 24 Допзадания | не входят (см. `limitations.md`) |

| Критерий приёмки | Где проверяется |
|---|---|
| 1 Форматы диапазона | Task 2, 12 |
| 2 ≥ 3 воркера | Task 21, 25 |
| 3 Динамическая выдача | Task 13, 21 |
| 4 Потоки глобально/индивидуально | Task 10, 21 |
| 5 Нет дублей | Task 9, 15, 27 |
| 6 Передача блока после отказа | Task 13, 21, 27 |
| 7 Восстановление координатора | Task 22, 27 |
| 8 Докачка/перезапуск | Task 19, 21 |
| 9 Нехватка места ⇒ нет новых заданий | Task 14, 19, 27 |
| 10 UI: прогресс, скорость, загрузки, метрики | Task 23 |
| 11 Старт/пауза/продолжение/стоп | Task 12, 23 |
| 12 Классификация ошибок и журнал | Task 6, 18, 23 |
| 13 429 ⇒ снижение частоты | Task 17, 21 |
| 14 SSH: роли + журнал | Task 11, 24 |
| 15 Секреты не утекают | Task 8, 11, 24 |
| 16 Нет обхода ограничений | Task 18 (`forbidden` — один запрос; HLS не качается) |
| 17 Тесты проходят | Task 26 |

## Self-review

- **Покрытие спеки:** разделы 1–23 и 17 критериев сопоставлены задачам (таблицы выше). Раздел 24 (повышенной сложности) намеренно вне объёма.
- **Согласованность типов:** `IdRange`, `ItemResult`, `LeasedChunk`, `DesiredConfig`, `WorkerSnapshot`, `Decision` определены один раз (Tasks 2, 15, 13, 14) и используются в зависимых задачах с теми же именами.
- **Известные допущения:** формат настоящей страницы kinescope.io снят 2026-10-11 по одному существующему и двум несуществующим ID; парсер должен быть тестируем на сохранённой фикстуре, а при изменении вёрстки — давать `parse_error`, а не `not_found`.
- **Риск:** объём большой (29 задач). Рекомендуемая вертикальная «ступень 1» — Tasks 1–6, 9, 13, 16, 18, 21 — уже даёт работающую минимальную систему.
