# LabCrawler — распределённая система обнаружения и загрузки видеоматериалов

Лабораторная работа: координатор распределяет небольшие арендуемые блоки диапазона числовых идентификаторов между
рабочими серверами; агенты проверяют `http://kinescope.io/{id}`, собирают метаданные и скачивают **явно разрешённые**
файлы; веб-интерфейс управляет заданиями и показывает мониторинг. Состояние хранится в PostgreSQL и переживает
перезапуски любых компонентов.

* Спецификация: `docs/spec/lab1.pdf`; план реализации: `docs/superpowers/plans/`.
* **Реализованы все требования, включая необязательный раздел 24** (13 дополнительных заданий: адаптивные блоки,
  автомасштабирование, раздельные очереди, репликация в S3, дедупликация, квоты, автообновление агентов, трассировка,
  уведомления, высокая доступность, прогноз дисков, управление пропускной способностью, подписанные сообщения) —
  [docs/advanced-features.md](docs/advanced-features.md). Установка агента по SSH проверена на настоящем SSH-сервере.
* **Что скачивается.** Для `kinescope.io` система определяет «разрешено ли» технически (политика `open_streams`): скачивается
  HLS-поток, который сервис открыто отдаёт анонимному клиенту (200, VOD, без шифрования и DRM). 401/403, шифрование, DRM и
  прямой эфир — отказ без обхода (раздел 7, критерий 16). Реальный материал проверен: `python scripts/live_download.py 200673499`.
  Подробнее — [docs/architecture.md](docs/architecture.md), [docs/limitations.md](docs/limitations.md).

## Быстрый старт (Ubuntu Linux + Docker Compose)

Требования: **Ubuntu 24.04+** (или другой современный Linux), Docker Engine с плагином `docker compose`, Git. Подробная пошаговая инструкция — в [docs/install.md](docs/install.md).

1. **Автоматическая установка и запуск одной ссылкой с GitHub:**

   - **Ubuntu Linux (24.04+):** скрипт сам поставит Docker и плагин `docker compose` (если их нет), склонирует репозиторий, откроет порт `8443` в `ufw` (если включён), сгенерирует секреты и поднимет координатор (локальные агенты и `mock` не запускаются):

   ```bash
   curl -fsSL https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.sh | bash
   ```

   - **Windows 10/11 (PowerShell):** поставит Git/Docker Desktop при необходимости, запустит Docker, склонирует репозиторий и поднимет координатор:

   ```powershell
   irm https://raw.githubusercontent.com/MizukuYT/labcrawler/main/install.ps1 | iex
   ```

   *(Либо вручную, если Docker уже установлен:)*

   ```bash
   git clone https://github.com/MizukuYT/labcrawler.git && cd labcrawler
   docker compose up -d --build
   ```

Веб-интерфейс координатора откроется по адресу `https://<IP_хоста>:8443` (пользователи по умолчанию: `administrator`, `sasha`, `egor`, `stefan` с паролем `LabCrawler2026` из `LC_DEMO_PASSWORD`; при включённом `ufw` откройте порт: `sudo ufw allow 8443/tcp`).

2. **Подключение удалённых агентов (3 ВМ на Linux через SSH + Ansible):**
   - Подготовьте 3 виртуальные машины с Ubuntu Server и открытым SSH (`openssh-server`).
   - В веб-интерфейсе координатора откройте **Серверы → `+ Добавить агента`**, укажите имя агента (например, `worker-1`), IP, порт SSH (`22`), логин (обычно `root` или пользователь с `sudo`) и **пароль** либо **приватный SSH-ключ**.
   - Нажмите установить — бэкенд координатора запустит `ansible-playbook` (`deploy/ansible/deploy_agent.yml`), автоматически установит Docker на целевой ВМ, соберёт и запустит удалённый агент в Docker-контейнере `lc-agent` и зарегистрирует его в координаторе.

3. **Работа с реальным Kinescope:** в разделе **Задания** укажите ссылку или ID реального видео `kinescope.io` (например, `200673499`).

Остановка стека: `docker compose down` (с удалением БД и томов: `docker compose down -v`).

Тесты (для разработки):

```bash
docker compose -f deploy/compose.test.yml up -d postgres   # БД для тестов (порт 5433)
pytest                                                     # модульные, интеграционные, отказоустойчивость
pytest -m docker                                           # Docker: компоновка, S3-репликация, установка агента по SSH
pytest -m load -s                                          # нагрузочные тесты
```

## Структура

| Путь | Содержимое |
|---|---|
| `common/lc_common/` | Диапазоны, блоки, повторы, пути, автоматы состояний, логирование, схемы протокола |
| `coordinator/lc_coordinator/` | Координатор: модели и миграции БД, аренда блоков, приём результатов, балансировка, алерты, API, веб-интерфейс, SSH-шлюз, CLI |
| `agent/lc_agent/` | Агент: heartbeat, проверка ID, парсер kinescope, загрузчик с докачкой, ограничение частоты, метрики |
| `mock/lc_mock/` | Управляемый имитатор kinescope.io (200/404/403/429/500, задержки, обрывы, Range) |
| `tests/` | Модульные (`unit`), интеграционные (`integration`), отказоустойчивость (`fault`), нагрузочные (`load`) |
| `deploy/` | Dockerfile (координатор, агент, чистый SSH-сервер), Docker Compose стенд (два координатора, S3), Caddy (TLS, балансировка) |
| `docs/` | Архитектура, API, установка, руководство оператора, диаграммы, отчёты, матрица требований |

## Документация

[Архитектура](docs/architecture.md) · [Дополнительные задания (раздел 24)](docs/advanced-features.md) · [API](docs/api.md) · [Установка и обновление](docs/install.md) · [Сервер на Linux в VirtualBox](docs/linux-vm-setup.md) · [Итоговый аудит](docs/final-audit.md) · [Показ на настоящих серверах](docs/real-servers-demo.md) ·
[Руководство оператора](docs/operator-guide.md) · [Демонстрация и отказ сервера](docs/demo-failover.md) ·
[Памятка студента (запуск, показ, защита)](docs/student-guide.md) · [Соответствие спецификации](docs/compliance.md) · [Схема БД](docs/db-schema.md) ·
[Матрица требований](docs/test-matrix.md) · [Отчёт о нагрузке](docs/load-report.md) · [Ограничения](docs/limitations.md) ·
диаграммы: [компоненты](docs/diagrams/components.md), [выдача блока](docs/diagrams/lease-sequence.md),
[состояния задания](docs/diagrams/job-states.md).
