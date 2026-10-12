# Статус на паузе (2026-10-11) и как продолжить

Работа поставлена на паузу: фоновые тесты остановлены, стенд Docker снят (`down -v`), код и документы сохранены (коммит).
Осталась запущенной только БД для тестов (`projectpython-postgres-1`, порт 5433; поднять: `docker compose up -d postgres`).

## Что сделано

* Все обязательные разделы 1–23 ТЗ (координатор, агенты, интерфейс, БД, mock, SSH-шлюз, мониторинг, отказоустойчивость, тесты,
  документация, демонстрация 14 шагов, 17 критериев приёмки). Скачивание реального kinescope.io — политика `open_streams`.
* **Раздел 24 (все 13 пунктов)** — описание: `docs/advanced-features.md`; демонстрация: `scripts/demo_advanced.py` (15 шагов, все
  прошли суммарно за два прогона), тесты — `docs/test-matrix.md`, раздел 3а.
* Установка/обновление агента по SSH проверена на настоящем OpenSSH-сервере (контейнер): `tests/integration/test_deploy_real_ssh.py`.
* Дополнительно найдено и исправлено на живом стенде: сверка «осиротевших» копий файлов после гибели агента (`reconcile`),
  недоступный для непривилегированного координатора сертификат УЦ (`ca-publisher`), фильтр трейсов по заданию.

## Что осталось

Всё проверено 2026-10-12 на текущем коде: pytest 656 пройдено / 1 пропущен; `pytest -m docker` 9/9; `pytest -m load` 6/6;
`demo.py` 14/14; `demo_advanced.py` 15/15 одним прогоном; прогон ВСЕЙ системы на настоящем kinescope.io (`scripts/live_system_run.py`) — пройден.

Настоящие серверы (четыре ВМ Ubuntu 24.04.5 в VirtualBox: 192.168.0.91 — оригинал, 192.168.0.32/.55/.87 — клоны) подключены и проверены
2026-10-12: установка агентов по SSH (`systemd --user`), задание на четырёх серверах, отказ агента и возврат
(`scripts/vm_demo.py --fail-demo`). Запуск: `docker compose -f deploy/compose.demo.yml -f deploy/compose.vm.yml up -d --build`, затем
`python scripts/vm_demo.py --server labcrawler-w1=192.168.0.91:6 --server labcrawler-w2=192.168.0.32:4 --server labcrawler-w3=192.168.0.55:8 --server labcrawler-w4=192.168.0.87:16 --victim labcrawler-w3 --ids 12000 --fail-demo`.
Нужны: правило брандмауэра Windows для портов 8443 и 9000, строка `<IP ноутбука> coordinator-tls mock` в `/etc/hosts` каждой ВМ, ключи хостов ВМ в
`secrets/known_hosts` (после правки — перезапуск координаторов). Адреса ВМ задаёт DHCP роутера: при смене адреса обновите команду и `known_hosts`.

## Известные тонкости окружения

* Не запускать `taskkill /IM python.exe` — только по PID.
* Если тесты «зависли»: проверить, не осталась ли незакрытая `Session` (держит блокировку и вешает `DROP SCHEMA` в фикстуре).
* Если ошибка `schema "public" does not exist` в тестах: `docker exec projectpython-postgres-1 psql -U lc -d lc_test -c "CREATE SCHEMA IF NOT EXISTS public"`.
* Сборка образов Docker долгая (первый раз 5–10 мин); `scripts/gen_secrets.py` безопасно запускать повторно.
