# Диаграмма последовательности выдачи блока

```mermaid
sequenceDiagram
    autonumber
    participant A as Агент
    participant C as Координатор
    participant DB as PostgreSQL
    participant T as Целевой сервис

    A->>C: POST /lease (Bearer-токен)
    C->>C: balancer.can_lease(CPU, RAM, диск, ошибки, число блоков)
    alt выдача запрещена (low_disk, overloaded, error_storm, no_threads …)
        C-->>A: 204 + X-Lease-Denied: причина
    else можно выдать
        C->>DB: BEGIN; SELECT job FOR UPDATE
        C->>DB: SELECT chunk WHERE queued OR lease просрочена<br/>FOR UPDATE SKIP LOCKED LIMIT 1
        alt есть вернувшийся/просроченный блок
            DB-->>C: chunk (attempt+1 при просроченной аренде, next_id сохранён)
        else новый блок от курсора job.next_start
            C->>DB: INSERT range_chunks (job, start, end) UNIQUE
        end
        C->>DB: UPDATE leased_by, leased_at, lease_expires_at = now()+30 s; COMMIT
        C-->>A: 200 {chunk_id, range, next_id, attempt, retry_ids, desired}
    end

    loop по батчам из 50 ID
        A->>T: GET /{id} (лимит rps, потоки, Retry-After)
        T-->>A: 404 / 403 / 429 / 5xx / 308→200
        A->>T: HEAD файла (только если скачивание явно разрешено)
        A->>C: POST /progress {items, next_id, attempt}
        C->>DB: проверка владельца (leased_by, attempt) — fencing
        alt аренда потеряна (блок выдан другому)
            C-->>A: 409 Conflict → агент бросает блок
        else аренда действует
            C->>DB: UPSERT items/metadata/downloads/files; next_id = max(next_id, …); продление аренды
            C-->>A: 200
        end
    end

    A->>C: POST /complete {chunk_id, attempt}
    C->>DB: SELECT job FOR UPDATE; chunk.status = done; settle(); maybe_finish()
    C-->>A: 200

    Note over C,DB: Агент пропал: фоновый reaper каждые 5 с возвращает блоки с lease_expires_at < now()<br/>в очередь (attempt+1); следующий lease выдаёт блок другому серверу с сохранённым next_id.
```

Порядок блокировок везде один: **сначала строка задания, затем блок** — это исключает взаимоблокировки между
`lease`, `complete`, `fail` и `reap`. Время аренды считается только временем БД.
