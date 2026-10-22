# Диаграмма компонентов

```mermaid
flowchart LR
    subgraph Браузер
        UI[Веб-интерфейс<br/>панель, серверы, задания,<br/>результаты, журнал, библиотека, команда по SSH]
    end
    subgraph Координатор
        API[HTTP API + UI<br/>FastAPI]
        LEASE[Аренда блоков<br/>leasing · balancer]
        ING[Приём результатов<br/>идемпотентный ingest]
        LOOPS[Фоновые процессы<br/>reaper · alerts · stop conditions]
        SSHGW[SSH-шлюз<br/>WebSocket · policy · audit]
        DEPLOY[Установка агента по SSH]
        CTRL[Контроллеры лидера<br/>автомасштабирование · пропускная способность ·<br/>раскатка обновлений · квоты · прогноз диска]
        NOTIFY[Уведомления<br/>outbox · e-mail · Telegram · webhook]
        TRACE[Трассировка<br/>спаны · traceparent · OTLP]
        HA[Выбор лидера<br/>advisory-блокировка PostgreSQL]
    end
    DB[(PostgreSQL<br/>единственный источник истины)]
    SECRETS[(Менеджер секретов<br/>файлы /run/secrets)]
    subgraph Рабочий сервер
        AG[Агент<br/>heartbeat · lease · checks · downloads]
        FS[(Каталог хранения<br/>id-prefix/id/video + metadata.json)]
        JR[(Журнал загрузок<br/>SQLite)]
        SSHD[sshd]
    end
    TARGET[[Целевой сервис<br/>kinescope.io / mock]]
    TLS{{TLS-балансировщик<br/>Caddy · 2 экземпляра координатора}}
    OBJ[(Объектное хранилище<br/>S3-совместимое)]
    EXT[[Почта · Telegram · webhook]]

    UI -- HTTPS / WSS --> TLS --> API
    API --> LEASE & ING & SSHGW & DEPLOY
    LEASE & ING & LOOPS & CTRL & NOTIFY & TRACE & HA --> DB
    NOTIFY --> EXT
    AG -- реплики файлов --> OBJ
    SSHGW & DEPLOY -. ключ из .-> SECRETS
    AG -- HTTPS, Bearer-токен --> TLS
    AG -- HTTP GET/HEAD/Range --> TARGET
    AG --> FS
    AG --> JR
    SSHGW -- SSH (ключ только на стороне координатора) --> SSHD
    DEPLOY -- SSH/SFTP --> SSHD
```

Ключевые границы:

* **Служебные сообщения подписаны** (HMAC-SHA256, ответы привязаны к запросу); пакет обновления агента проверяется подписью и SHA-256.
* **Несколько экземпляров координатора** работают с одной БД; фоновые процессы выполняет лидер, выбранный блокировкой PostgreSQL.
* **Агент не получает весь диапазон** — только небольшие арендуемые блоки (по умолчанию 5000 ID).
* **База данных — единственный источник истины.** Координатор не хранит в памяти ничего, что нельзя восстановить из БД.
* **Ключи SSH никогда не покидают координатор** и не передаются браузеру.
* Агент ходит только к координатору и целевому сервису (сетевые права ограничены на уровне стенда).
