# Установка, запуск и обновление

## Требования

* **Ubuntu Linux 24.04 LTS+** (актуальный релиз Ubuntu Server / Desktop) с установленным Docker Engine 24+ и плагином `docker compose`;
* Для удалённых воркеров — отдельные виртуальные машины / серверы Linux (рекомендуется 3 ВМ на Ubuntu для проверки распределённой работы) с запущенным `sshd` и сетевой связностью с хостом координатора по портам `22` (от координатора к ВМ) и `8443` (от ВМ к координатору);
* ~2 ГБ свободного места под образы Docker.

## 1. Развёртывание координатора на Ubuntu (одной командой)

### 1.1. Автоматическая установка с GitHub одной ссылкой

На свежем сервере **Ubuntu (24.04+ / 22.04+)** достаточно выполнить одну команду:

```bash
curl -fsSL https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.sh | bash
```

На **Windows 10/11 (PowerShell)** — тоже одна команда ([install.ps1](../install.ps1)):

```powershell
irm https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.ps1 | iex
```

Скрипт [install.sh](../install.sh) (для Linux) или [install.ps1](../install.ps1) (для Windows) полностью автоматически:
1. Установит `git`, `curl`, Docker Engine и плагин `docker compose` (если ещё не установлены);
2. Склонирует репозиторий `https://github.com/MizukuYT/labcrawler.git` в `~/labcrawler` (или обновит при повторном запуске);
3. При включённом `ufw` откроет порт `8443/tcp`;
4. Поднимет весь стек координатора одной командой `docker compose up -d --build` и дождётся готовности `https://<IP_хоста>:8443`.

### 1.2. Ручная установка Docker и запуск через `docker compose`

Если нужно поставить Docker и поднять координатор вручную:

```bash
sudo apt update && sudo apt install -y ca-certificates curl git ufw
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update && sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
sudo usermod -aG docker "$USER"
```

Перезайдите в сессию (или выполните `newgrp docker`) и поднимите координатор одной командой:

```bash
git clone https://github.com/MizukuYT/labcrawler.git
cd labcrawler
docker compose up -d --build
```

Что поднимает корневой `docker-compose.yml`:
* `init-secrets` — одноразовый контейнер, который автоматически генерирует пароль БД, секрет сессий, ключ подписи сообщений агентов (`signing_key`) и Ed25519 SSH-ключ координатора в Docker-томе `lc_secrets`;
* `postgres` — PostgreSQL 16 (внутренняя сеть `db`);
* `migrate` и `bootstrap` (`--agents 0`) — применяют миграции БД и создают учётные записи по умолчанию (`administrator`, `operator`, `viewer`, а также `sasha`, `egor`, `stefan` с паролем `LabCrawler2026` или значением `LC_DEMO_PASSWORD`);
* `coordinator-1` и `coordinator-2` — два экземпляра координатора с режимом установки агентов `LC_AGENT_DEPLOY_MODE=ansible`;
* `caddy` и `ca-publisher` — TLS-обратный прокси на порту `8443` (HTTP `8080`) и публикатор внутреннего корневого сертификата УЦ.

> **Важно:** локальные агенты и `mock`-сервис в рабочем стеке `docker-compose.yml` **не запускаются**. Все агенты разворачиваются только на удалённых машинах.

Если включён брандмауэр `ufw`, разрешите входящие подключения к веб-интерфейсу и API координатора:

```bash
sudo ufw allow 8443/tcp
```

Проверьте готовность сервисов:

```bash
docker compose ps
```

Откройте `https://<IP_вашего_хоста>:8443` и войдите под пользователем `administrator` (пароль `LabCrawler2026`). Если используется собственный внешний адрес координатора для агентов, задайте перед запуском `export LC_PUBLIC_URL=https://<IP_или_домен>:8443`.

Остановка: `docker compose down` (с удалением томов и БД: `docker compose down -v`).

### 1.3. Подключение 3 удалённых агентов на ВМ Linux (через SSH + Ansible)

1. На каждой из **3 виртуальных машин Ubuntu** убедитесь, что запущен SSH-сервер (`sudo apt update && sudo apt install -y openssh-server`) и разрешён доступ по SSH (логин/пароль или ключ, от `root` либо пользователя с `sudo`). Узнайте IP-адрес каждой ВМ (`ip -4 addr`).
2. В веб-интерфейсе координатора перейдите в **Серверы → `+ Добавить агента`**:
   * задайте имя (`worker-1`, `worker-2`, `worker-3`), IP-адрес, SSH-порт (`22`), имя пользователя (например, `root` или пользователя с `sudo`);
   * выберите способ входа (**пароль** либо **приватный SSH-ключ**) и нажмите кнопку установки.
3. На бэкенде координатора запускается **Ansible** (`ansible-playbook deploy/ansible/deploy_agent.yml`), который:
   * проверяет хост по SSH и при отсутствии автоматически устанавливает `docker.io` на удалённой ВМ;
   * настраивает каталог воркера, прописывает при необходимости адрес координатора и сертификат УЦ (`ca.crt`), передаёт одноразовый `enroll.token` (`0600`);
   * собирает на ВМ образ удалённого агента и запускает Docker-контейнер `lc-agent` (`--restart unless-stopped --network host`).
4. Повторите для `worker-2` и `worker-3` — все три удалённых агента появятся на вкладке **Серверы** со статусом **на связи**.

### 1.4. Проверка с реальным видео Kinescope

1. В разделе **Задания** нажмите создание нового задания.
2. Оставьте источник `kinescope.io (реальный сервис)` и укажите реальный числовой ID или диапазон ID видео Kinescope (например, `200673499`).
3. Нажмите запустить — удалённые Docker-агенты на ваших ВМ выполнят реальный разбор метаданных и скачивание видео с `kinescope.io`, а готовые файлы появятся в разделе **Библиотека**.

### Автономная проверка в Docker (`pytest -m docker`)

Для разработчиков сохранена отладочная конфигурация с тестовой БД (`deploy/compose.test.yml`) и расширенным стендом для автотестов (`deploy/compose.demo.yml`).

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
   внутренним УЦ — `LC_AGENT_CA_FILE`): в режиме `LC_AGENT_DEPLOY_MODE=ansible` (по умолчанию в Docker Compose) координатор
   запускает Ansible (`deploy/ansible/deploy_agent.yml`) и разворачивает агента на целевой машине в Docker-контейнере `lc-agent`;
   в режиме `ssh_venv` используется установка в virtualenv.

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
docker compose -f deploy/compose.test.yml up -d postgres   # PostgreSQL для тестов (порт 5433)
pytest                                                     # модульные, интеграционные, отказоустойчивость
pytest -m docker                                           # развёртывание в Docker Compose (долго)
pytest -m load                                             # нагрузочные тесты
```
