# Диаграмма компонентов

```mermaid
flowchart LR
    subgraph Браузер
        UI[Веб-интерфейс<br/>панель, серверы, задания,<br/>результаты, журнал, SSH-терминал]
    end
    subgraph Координатор
        API[HTTP API + UI<br/>FastAPI]
        LEASE[Аренда блоков<br/>leasing · balancer]
        ING[Приём результатов<br/>идемпотентный ingest]
        LOOPS[Фоновые процессы<br/>reaper · alerts · stop conditions]
        SSHGW[SSH-шлюз<br/>WebSocket · policy · audit]
        DEPLOY[Установка агента по SSH]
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
    TLS{{TLS-прокси<br/>Caddy}}

    UI -- HTTPS / WSS --> TLS --> API
    API --> LEASE & ING & SSHGW & DEPLOY
    LEASE & ING & LOOPS --> DB
    SSHGW & DEPLOY -. ключ из .-> SECRETS
    AG -- HTTPS, Bearer-токен --> TLS
    AG -- HTTP GET/HEAD/Range --> TARGET
    AG --> FS
    AG --> JR
    SSHGW -- SSH (ключ только на стороне координатора) --> SSHD
    DEPLOY -- SSH/SFTP --> SSHD
```

Ключевые границы:

* **Агент не получает весь диапазон** — только небольшие арендуемые блоки (по умолчанию 5000 ID).
* **База данных — единственный источник истины.** Координатор не хранит в памяти ничего, что нельзя восстановить из БД.
* **Ключи SSH никогда не покидают координатор** и не передаются браузеру.
* Агент ходит только к координатору и целевому сервису (сетевые права ограничены на уровне стенда).
