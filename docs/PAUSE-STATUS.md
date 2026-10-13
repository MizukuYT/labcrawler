# Статус (2026-10-13): работа завершена, проект сохранён

Все проверки на итоговом коде пройдены (см. [final-audit.md](final-audit.md)): `pytest` 669, `pytest -m docker` 9/9, `pytest -m load` 6/6,
`demo.py` 14/14, `demo_advanced.py` 15/15, показ на четырёх настоящих серверах, прогон на реальном kinescope.io, файл 30 ГиБ (на ноутбуке).
Готовность ≈ 99 % (оставшееся — ограничения, которые нельзя убрать, [limitations.md](limitations.md)).

Стенд Docker и тестовая БД остановлены (`docker compose … stop`), данные в томах Docker сохранены. Виртуальные машины `worker-1…worker-4`
(по 2 ГБ ОЗУ) выключаются по [real-servers-demo.md](real-servers-demo.md), раздел 1.

## Как продолжить / показать
1. Включить второй компьютер и четыре ВМ, подождать 1–2 минуты.
2. Ноутбук: Docker Desktop, затем `docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml up -d` (пароль для входа — в `secrets/demo-users.txt`).
   Если база стенда пересоздавалась с нуля, агенты на ВМ нужно зарегистрировать заново — это делает `scripts/vm_demo.py`.
3. Показ: `python scripts/vm_demo.py --server worker-1=192.168.0.91:4 --server worker-2=192.168.0.32:8 --server worker-3=192.168.0.55:16 --live-server worker-4=192.168.0.87:6 --victim worker-2 --ids 12000 --fail-demo`.
4. Для проверки на контейнерах: `python scripts/demo.py` (14 шагов ТЗ) и `python scripts/demo_advanced.py` (15 шагов раздела 24).
5. Нужны: правило брандмауэра Windows для портов 8443 и 9000, строка `<IP ноутбука> coordinator-tls mock` в `/etc/hosts` каждой ВМ, ключи хостов ВМ в
   `secrets/known_hosts` (после правки — перезапуск координаторов). Адреса ВМ выдаёт DHCP роутера: при смене обновите команду и `known_hosts`.

## Известные тонкости окружения
* Не завершать `python.exe` по имени — только по PID конкретных своих процессов.
* Если тесты «зависли»: проверить, не запущен ли другой прогон на той же тестовой БД (`projectpython-postgres-1`, порт 5433; поднять: `docker compose up -d postgres`).
* Если ошибка `schema "public" does not exist`: `docker exec projectpython-postgres-1 psql -U lc -d lc_test -c "CREATE SCHEMA IF NOT EXISTS public"`.
* Сборка образов при медленной сети может прерваться обрывом загрузки с PyPI: достаточно повторить (зависимости кэшируются отдельным слоем).
* Файлы с CRLF: правки скриптами Python на Windows записывают CRLF, а в репозитории принят LF (`sed -i 's/\r$//' файл`).
* Не давать ВМ больше 2 ГБ ОЗУ на компьютере с 16 ГБ при четырёх ВМ: они «замерзают».

## Дополнение (2026-10-14): упрощение сайта

Коммит `562a36a`: добавление сервера одной формой (SSH-проверка + установка агента), создание задания без YAML, добавление сервера из реестра в
идущее задание, свёрнутые подробности, короткое меню. Запуск — `start.bat`, остановка — `stop.bat`, памятка — [cheatsheet.md](cheatsheet.md).

Что осталось проверить завтра: установку агента на настоящую ВМ через «Добавить и подключить» (ВМ были выключены); два нестабильных теста
(`tests/integration/test_ha.py::test_resigned_node_never_returns_to_leadership`, `tests/integration/test_recovery.py::test_coordinator_restart_mid_job_loses_nothing`)
упали в полном прогоне под нагрузкой, но отдельно проходят.
