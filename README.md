# LabCrawler — распределённая система обнаружения и загрузки видеоматериалов

Лабораторная работа: координатор распределяет небольшие арендуемые блоки диапазона числовых идентификаторов между
рабочими серверами; агенты проверяют `http://kinescope.io/{id}`, собирают метаданные и скачивают **явно разрешённые**
файлы; веб-интерфейс управляет заданиями и показывает мониторинг. Состояние хранится в PostgreSQL и переживает
перезапуски любых компонентов.

* Спецификация: `docs/spec/lab1.pdf`; план реализации: `docs/superpowers/plans/`.
* **Что скачивается.** Для `kinescope.io` система определяет «разрешено ли» технически (политика `open_streams`): скачивается
  HLS-поток, который сервис открыто отдаёт анонимному клиенту (200, VOD, без шифрования и DRM). 401/403, шифрование, DRM и
  прямой эфир — отказ без обхода (раздел 7, критерий 16). Реальный материал проверен: `python scripts/live_download.py 200673499`.
  Подробнее — [docs/architecture.md](docs/architecture.md), [docs/limitations.md](docs/limitations.md).

## Быстрый старт

```bash
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"     # Linux/macOS: .venv/bin/pip
python scripts/gen_secrets.py
docker compose -f deploy/compose.demo.yml up -d --build          # https://localhost:8443
python scripts/demo.py --no-up                                   # 14 шагов демонстрации, PASS/FAIL
```

Тесты:

```bash
docker compose up -d postgres      # БД для тестов (порт 5433)
pytest                             # модульные, интеграционные, отказоустойчивость
pytest -m docker                   # развёртывание в Docker Compose
pytest -m load -s                  # нагрузочные тесты
```

## Структура

| Путь | Содержимое |
|---|---|
| `common/lc_common/` | Диапазоны, блоки, повторы, пути, автоматы состояний, логирование, схемы протокола |
| `coordinator/lc_coordinator/` | Координатор: модели и миграции БД, аренда блоков, приём результатов, балансировка, алерты, API, веб-интерфейс, SSH-шлюз, CLI |
| `agent/lc_agent/` | Агент: heartbeat, проверка ID, парсер kinescope, загрузчик с докачкой, ограничение частоты, метрики |
| `mock/lc_mock/` | Управляемый имитатор kinescope.io (200/404/403/429/500, задержки, обрывы, Range) |
| `tests/` | Модульные (`unit`), интеграционные (`integration`), отказоустойчивость (`fault`), нагрузочные (`load`) |
| `deploy/` | Dockerfile, Docker Compose стенд, Caddy (TLS) |
| `docs/` | Архитектура, API, установка, руководство оператора, диаграммы, отчёты, матрица требований |

## Документация

[Архитектура](docs/architecture.md) · [API](docs/api.md) · [Установка и обновление](docs/install.md) ·
[Руководство оператора](docs/operator-guide.md) · [Демонстрация и отказ сервера](docs/demo-failover.md) ·
[Памятка студента (запуск, показ, защита)](docs/student-guide.md) · [Соответствие спецификации](docs/compliance.md) · [Схема БД](docs/db-schema.md) ·
[Матрица требований](docs/test-matrix.md) · [Отчёт о нагрузке](docs/load-report.md) · [Ограничения](docs/limitations.md) ·
диаграммы: [компоненты](docs/diagrams/components.md), [выдача блока](docs/diagrams/lease-sequence.md),
[состояния задания](docs/diagrams/job-states.md).
