# Описание API

Полный перечень методов (31) — в [`api-reference.md`](api-reference.md) и [`openapi.json`](openapi.json), на работающем
координаторе — интерактивная страница `/api/docs`. Ниже — смысл и контракт.

Общие правила: JSON, время в UTC (ISO 8601), версия протокола агента — заголовок `X-Agent-Api: 1` (мажорная версия
должна совпадать, минорные совместимы; иначе `426`). Ошибки: `401` не аутентифицирован, `403` нет прав либо неверный
CSRF-токен, `404`, `409` конфликт (недопустимый переход состояния, потерянная аренда), `422` ошибка валидации,
`429` слишком много попыток входа, `503` БД временно недоступна (с `Retry-After: 5`).

## Аутентификация и роли

* Люди: `POST /api/auth/login {username, password}` → cookie `lc_session` (`HttpOnly; Secure; SameSite=Strict`) и
  `csrf_token`. Для всех не-GET запросов нужен заголовок `X-CSRF-Token`. Пять неудачных входов за минуту с одного IP → `429`.
* Роли: `viewer` (чтение) < `operator` (управление заданиями) < `administrator` (серверы, SSH, аудит, токены).
* Агенты: `POST /api/workers/register` по **одноразовому** токену регистрации → постоянный Bearer-токен агента
  (в БД хранится только SHA-256). Токен агента A не открывает ресурсы агента B (`403`).

## Задания (`/api/jobs…`)

| Метод и путь | Роль | Назначение |
|---|---|---|
| `POST /api/jobs` | operator | Создать задание: `{name, config_yaml}` или `{config}`; ответ содержит одноразовые `enrollment_tokens` новых серверов |
| `GET /api/jobs`, `GET /api/jobs/{id}` | viewer | Список; детали со статистикой (`processed`, `found`, `downloaded`, `errors`, `bytes_downloaded`, `by_status`, `chunks`) |
| `POST /api/jobs/{id}/start` | operator | `created → validating → running` |
| `POST /api/jobs/{id}/pause` | operator | **Мягкая пауза**: новые блоки не выдаются, текущие дорабатываются (`pausing → paused`) |
| `POST /api/jobs/{id}/resume` | operator | `paused/stopped → running` |
| `POST /api/jobs/{id}/stop` | operator | **Немедленная остановка**: агенты отменяют операции и возвращают блоки с контрольными точками (`stopping → stopped`) |
| `POST /api/jobs/{id}/restart` | operator | Новая попытка (`attempt_no + 1`); найденные результаты сохраняются |
| `POST /api/jobs/{id}/retry-failed` | operator | Вернуть ошибочные (`failed`, `retry_wait`, `rate_limited`, `cancelled`) в обработку: затронутые завершённые блоки получают `retry_ids` |
| `PATCH /api/jobs/{id}/live` | operator | Потоки и лимиты **на лету**: `{threads: {сервер: N}, threads_global, global_rate_limit_rps, download_rate_limit_rps, worker_rate_limits}` |
| `POST /api/jobs/{id}/servers` | administrator | Добавить сервер без остановки задания (`ServerCfg`) |
| `PATCH /api/jobs/{id}/servers/{name}` | operator | Включить/отключить сервер: `{enabled}` |
| `GET /api/jobs/{id}/items` | viewer | Результаты: фильтры `status` (список), `worker`, `from_id`, `to_id`, `q`, `limit`, `offset`; `format=json\|csv` (CSV защищён от формул-инъекций) |
| `GET /api/jobs/{id}/events` | viewer | Журнал: `level`, `worker_id`, `item_id`, `q`, `status`, `since`, `until` |

### Формат конфигурации задания

```yaml
job:
  range: {from: 0, to: 500000}        # либо "[A,B]", "A", "[A,]", пусто (от 0 без верхней границы)
  threads: 8                           # глобально; на сервере можно задать индивидуально — оно приоритетнее
  request_timeout_seconds: 20
  max_retries: 4
  global_rate_limit_rps: 2             # значение по умолчанию консервативно для реального хоста
  download_rate_limit_rps: null        # отдельный лимит загрузок
  chunk_size: 5000                     # размер блока (1000–10000 рекомендуется)
  lease_seconds: 30
  url_template: "http://kinescope.io/{id}"
  allowed_hosts: [kinescope.io, kinescopecdn.net]   # редиректы и ссылки загрузки только на эти хосты (по умолчанию так для kinescope.io)
  download_policy: open_streams        # explicit_only | open_streams (по умолчанию для kinescope.io — open_streams)
  hls_max_height: null                 # потолок качества видео, например 720; по умолчанию — лучшее
  stop_on_consecutive_missing: null    # выключено по умолчанию
  stop_after_seconds: null
  stop_after_ids: null
  max_id: null
servers:
  - {name: worker-01, host: 192.168.10.11, ssh_port: 22, ssh_user: downloader,
     ssh_key: /run/secrets/worker-01-key, threads: 8, storage_path: /data/videos, min_free_space_gb: 20}
```

SSH-ключи указываются **только ссылкой** на файл/секрет; значение ключа в конфигурации отвергается валидацией.

## Серверы и агенты (`/api/workers…`)

| Метод и путь | Кто | Назначение |
|---|---|---|
| `POST /api/workers/register` | агент (токен регистрации) | Регистрация → `{worker_id, token, heartbeat_interval=5, lease_seconds=30}` |
| `POST /api/workers/{id}/heartbeat` | агент | Ресурсы, метрики, активные загрузки → `{config_version, desired, commands}`; команды: `cancel`, `disabled`, `drop_chunk:N` |
| `POST /api/workers/{id}/lease` | агент | Выдать блок (`200`), либо `204` + `X-Lease-Denied` (причина: `low_disk`, `overloaded`, `error_storm`, `no_threads`, `disk_unknown`, `worker_disabled`) |
| `POST /api/workers/{id}/progress` | агент | Идемпотентное сохранение результатов + контрольная точка `next_id` + продление аренды; `409` — аренда потеряна |
| `POST /api/workers/{id}/complete` | агент | Блок завершён (повтор безопасен) |
| `POST /api/workers/{id}/fail` | агент | Вернуть блок (`error_code=cancelled` — без штрафа) |
| `GET /api/workers`, `GET /api/workers/{id}` | viewer | Состояние, ресурсы, heartbeat; **без секретов и хэшей токенов** |
| `PATCH /api/workers/{id}` | operator | `status: enabled\|disabled`, `threads`, `rate_limit_rps`, `host` |
| `GET /api/workers/{id}/metrics` | viewer | История метрик (CPU, RAM, диск, сеть, ID/с, статусы HTTP …) |
| `POST /api/workers/{id}/check` | administrator | Проверка доступности по SSH (координатор → сервер) |
| `POST /api/workers/{id}/deploy` | administrator | Установка/обновление агента по SSH |
| `POST /api/workers/{id}/rotate-token` | administrator | Отозвать токен агента и выдать новый одноразовый токен регистрации |
| `WS /ws/ssh/{id}` | administrator | SSH-терминал (см. ниже) |

### Гарантии выдачи блока

* Выдача атомарна (`FOR UPDATE SKIP LOCKED` под блокировкой строки задания): один блок не получат два агента, кроме
  повторной выдачи **после истечения аренды**.
* Любая запись по блоку проверяет пару `(leased_by, attempt)`; устаревший агент получает `409`, его данные не применяются.

### Что отправляет агент в `progress`

`ItemResult`: `external_id`, `status` (13 статусов раздела 7), `reason_code`, `http_status`, `attempts`, метаданные
(`title`, `source_url`, `download_url`, `mime`, `size`, `checksum`, `local_path`, даты, `extra`). Путь `local_path`
обязан лежать внутри каталога хранения сервера (`path_outside_storage` → `422` и событие безопасности).

## SSH-шлюз (WebSocket)

Подключение `wss://host/ws/ssh/{workerId}`; только `administrator`; `Origin` должен совпадать с хостом (защита от CSWSH);
первый кадр — `{"type":"auth","csrf":"…"}`. Далее кадры клиента: `input`, `resize`, `close`; кадры сервера: `ready`,
`output`, `denied`, `error`, `closed`. Сессия ограничена по времени (15 мин) и простою (5 мин); команды и блокировки
пишутся в аудит. Подробности — [architecture.md](architecture.md#ssh-шлюз).
