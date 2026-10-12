# Установка, запуск и обновление

## Требования

* Docker Desktop / Docker Engine 24+ с `docker compose` (демонстрационный стенд), либо Python 3.10+ и PostgreSQL 16 (ручная установка);
* ~2 ГБ свободного места под образы и тестовые файлы.

## 1. Быстрый старт: демонстрационный стенд (Docker Compose)

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"      # Linux/macOS: .venv/bin/pip
python scripts/gen_secrets.py                                       # секреты в secrets/ (в .gitignore)
docker compose -f deploy/compose.demo.yml up -d --build
```

Поднимаются: PostgreSQL, одноразовые `migrate` и `bootstrap`, **два экземпляра координатора** (`coordinator-1/2`, высокая
доступность), TLS-балансировщик Caddy, mock-сервис и три агента (`agent-1/2/3` с 4/8/16 потоками, каждый с `sshd` для
демонстрации SSH-шлюза). Профиль `advanced` добавляет резервный агент `agent-4`, «чистый» SSH-сервер `sshhost` и S3-хранилище `s3`
(раздел 24): `LC_DEMO_PROFILE=advanced docker compose -f deploy/compose.demo.yml --profile advanced up -d --build`.

* Интерфейс: **https://localhost:8443** (сертификат внутреннего УЦ Caddy; корневой сертификат:
  `docker compose -f deploy/compose.demo.yml exec caddy cat /data/caddy/pki/authorities/local/root.crt`).
* Пароли пользователей `viewer`/`operator`/`administrator` создаются случайно и не печатаются:
  ```bash
  docker compose -f deploy/compose.demo.yml run --rm --no-deps --entrypoint cat bootstrap /demo/demo-users.txt
  ```
* Mock-сервис: `http://localhost:9000` (админ-API `/_admin/*`, см. [operator-guide.md](operator-guide.md)).
* Остановка: `docker compose -f deploy/compose.demo.yml down` (`-v` — вместе с данными).

Агенты в стенде работают **без root** (sshd стартует от root только для демо), живут в сети без выхода в интернет и видят
только координатор (`https://coordinator-tls`, проверка сертификата по корневому сертификату Caddy) и mock.

### Демонстрационный сценарий

`python scripts/demo.py` (подробности — [demo-failover.md](demo-failover.md)) проходит 14 шагов раздела 23 спецификации
и печатает PASS/FAIL по каждому. `python scripts/demo_advanced.py` проходит 15 шагов по дополнительным заданиям раздела 24
(см. [advanced-features.md](advanced-features.md)).

## 2. Ручная установка (без контейнеров)

1. PostgreSQL 16: создайте БД и пользователя; строку подключения положите в файл (не в окружение):
   `echo 'postgresql+psycopg://lc:ПАРОЛЬ@localhost:5432/lc' > /etc/lc/database_url && chmod 600 /etc/lc/database_url`.
2. `pip install .` (или `pip install labcrawler-1.0.0-py3-none-any.whl`).
3. Миграции: `DATABASE_URL_FILE=/etc/lc/database_url lc-admin migrate`.
4. Пользователи: `LC_NEW_PASSWORD=… lc-admin create-user alice administrator` (или `--password-file`; пароль ≥ 10 символов).
5. Координатор за TLS-прокси (Caddy/nginx; WebSocket и заголовок `X-Forwarded-Proto: https` обязательны):
   ```bash
   export DATABASE_URL_FILE=/etc/lc/database_url LC_SESSION_SECRET_FILE=/etc/lc/session_secret \
          LC_SSH_KNOWN_HOSTS=/etc/lc/known_hosts LC_PUBLIC_URL=https://lc.example.org LC_SIGNING_KEY_FILE=/etc/lc/signing_key
   python -m lc_coordinator.serve        # слушает 0.0.0.0:8000
   ```
6. Агент на рабочем сервере (от **непривилегированного** пользователя):
   ```bash
   lc-agent --coordinator https://lc.example.org --name worker-01 --state-dir ~/lc-agent/state \
            --storage /data/videos --enroll-token-file ~/lc-agent/enroll.token
   ```
   Токен регистрации выдаётся при создании сервера (одноразовый). Агент сохраняет свой токен в `state.json` (0600).
   Можно ставить и обновлять агента из интерфейса по SSH (`POST /api/workers/{id}/deploy`, нужен `LC_PUBLIC_URL`; при HTTPS с
   внутренним УЦ — `LC_AGENT_CA_FILE`): координатор сам загружает пакет агента, создаёт virtualenv на сервере и запускает агента.
   На сервере нужны только `sshd` и Python 3.10+ с `venv`; пользователь — непривилегированный.

### Переменные окружения координатора

| Переменная | Назначение |
|---|---|
| `DATABASE_URL_FILE` / `DATABASE_URL` | Строка подключения (файл предпочтительнее) |
| `LC_SESSION_SECRET_FILE` / `LC_SESSION_SECRET` | Ключ подписи сессий (без него — эфемерный, сессии не переживают рестарт) |
| `LC_SSH_KNOWN_HOSTS` | Файл known_hosts: проверка ключей серверов для SSH-шлюза обязательна |
| `LC_SSH_INSECURE=1` | Только стенд: отключить проверку ключей хостов |
| `LC_SSH_MAX_SESSION_S`, `LC_SSH_IDLE_S` | Срок и простой SSH-сессии (по умолчанию 900 и 300 с) |
| `LC_INSECURE_COOKIES=1` | Только локальная отладка без TLS |
| `LC_PUBLIC_URL` | Адрес координатора для агентов (для установки по SSH) |
| `LC_AGENT_CA_FILE` | Сертификат УЦ, который кладётся на сервер при установке агента по SSH |
| `LC_SIGNING_KEY_FILE` / `LC_SIGNING_KEY` | Мастер-секрет ключей подписи сообщений агентов (без него выводится из секрета сессий) |
| `LC_AGENT_SIGNING` | `required` (по умолчанию) или `optional`: обязательность подписи служебных сообщений агента |
| `LC_NODE_ID`, `LC_NODE_URL` | Имя экземпляра координатора (режим высокой доступности) |
| `LC_TRACE_SAMPLE`, `LC_OTLP_ENDPOINT` | Доля трейсов (0…1) и адрес OTLP/HTTP-коллектора |
| `LC_HOOK_ALLOWED_HOSTS` | Хосты, на которые разрешено обращаться хукам автомасштабирования (пусто — запрещены) |
| `LC_BALANCER_CPU_LIMIT`, `LC_BALANCER_RAM_LIMIT` | Порог загрузки CPU / RAM в процентах (по умолчанию 90): выше — серверу не выдаются новые блоки |
| `LC_BALANCER_DISK_IO_LIMIT_MBS`, `LC_BALANCER_NET_LIMIT_MBPS` | Необязательные пороги скорости диска (МБ/с, чтение+запись) и сети (Мбит/с, вход+выход): выше — выдача блоков серверу приостанавливается (раздел 6.3). По умолчанию выключены |
| `LC_REQUEST_THREADS` | Сколько запросов API обрабатывается одновременно (по умолчанию 32, не больше размера пула БД) |
| `LC_BIND`, `LC_PORT`, `LC_FORWARDED_IPS`, `LC_LOG_LEVEL` | Сетевые параметры и уровень журнала |

### Высокая доступность

Запустите несколько экземпляров `python -m lc_coordinator.serve` с **одинаковыми** `DATABASE_URL_FILE`, `LC_SESSION_SECRET_FILE`,
`LC_SIGNING_KEY_FILE` и разными `LC_NODE_ID` за балансировщиком (пример — `deploy/caddy/Caddyfile`: `least_conn`, проверки
`/api/health`). Фоновые процессы выполняет автоматически выбранный лидер. Обновление — по одному экземпляру (скользящее): API всё
время доступно. HA самой PostgreSQL обеспечивается отдельно (управляемая БД, Patroni и т. п.).

## 3. Обновление

1. Соберите wheel: `python -m build` (пакет `labcrawler`), либо пересоберите образы: `docker compose … build`.
2. Резервная копия БД (`pg_dump`).
3. Обновите координатор и выполните миграции (`lc-admin migrate`; миграции аддитивны и обратимы: `alembic downgrade`).
   Подтверждённый прогресс хранится в БД и **не теряется**; блоки в работе вернутся в очередь по истечении аренды (≤ 45 с).
4. Обновите агентов автоматически: «Система» → «Автоматическое обновление агентов» (поэтапно, с откатом при неудаче; см.
   [advanced-features.md](advanced-features.md), п. 7) — либо из интерфейса/API `deploy` по SSH, либо вручную. Протокол совместим в пределах мажорной версии (`X-Agent-Api: 1`);
   агенты с другой версией получают предупреждение `agent_version_mismatch`. Рекомендуется обновлять агентов по одному:
   остановленный агент возвращает блоки с контрольными точками, задание не останавливается.

## 4. Ротация ключей и токенов

* **Токен агента**: `POST /api/workers/{id}/rotate-token` (администратор) либо `lc-admin rotate-tokens --worker NAME --out-dir DIR`
  (`--all` — все): старый токен отзывается сразу, новый одноразовый токен регистрации записывается в файл; доставьте его агенту
  (deploy по SSH или вручную) и перезапустите агента.
* **Ключ SSH шлюза**: сгенерируйте новую пару, добавьте открытый ключ в `authorized_keys` серверов, замените файл секрета,
  удалите старый ключ с серверов.
* **Секрет сессий**: смените `LC_SESSION_SECRET_FILE` и перезапустите координатор (все пользователи войдут заново).
* **Пароль пользователя**: `lc-admin reset-password NAME --password-file F`.

## 5. Тесты

```bash
docker compose up -d postgres                     # PostgreSQL для тестов (порт 5433)
pytest                                            # модульные, интеграционные, отказоустойчивость
pytest -m docker                                  # развёртывание в Docker Compose (долго)
pytest -m load                                    # нагрузочные тесты
```
