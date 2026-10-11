# Схема базы данных

Документ **генерируется** из моделей (`coordinator/lc_coordinator/models.py`) командой
`python scripts/gen_db_schema.py --write`; тест `tests/unit/test_docs.py` проверяет, что он актуален.
Миграции Alembic: `coordinator/lc_coordinator/migrations/versions/` (`0001` — схема, `0002` — `retry_ids`, `0003` — `leased_at`).
Все моменты времени — `timestamptz` (UTC). PostgreSQL — единственный источник достоверного состояния.

Уникальные ограничения, защищающие от дублей (раздел 17): `items(job_id, external_id)`,
`range_chunks(job_id, range_start, range_end)`, `files(download_id, storage_path)`, а также
`downloads(item_id, attempt)` и `media_metadata(item_id)`.


## ER-диаграмма

```mermaid
erDiagram
    downloads ||--o{ files : "download_id"
    items ||--o{ downloads : "item_id"
    items ||--o{ media_metadata : "item_id"
    jobs ||--o{ items : "job_id"
    jobs ||--o{ job_workers : "job_id"
    jobs ||--o{ range_chunks : "job_id"
    range_chunks ||--o{ items : "chunk_id"
    roles ||--o{ user_roles : "role_id"
    users ||--o{ audit_log : "user_id"
    users ||--o{ jobs : "created_by"
    users ||--o{ user_roles : "user_id"
    workers ||--o{ downloads : "worker_id"
    workers ||--o{ items : "worker_id"
    workers ||--o{ job_workers : "worker_id"
    workers ||--o{ range_chunks : "leased_by"
    workers ||--o{ worker_metrics : "worker_id"
    audit_log {
        BIGINT id PK
        DATETIME ts
        INTEGER user_id FK
        VARCHAR actor
        VARCHAR action
        VARCHAR target_type
        VARCHAR target_id
        VARCHAR ip
        JSONB details
    }
    downloads {
        BIGINT id PK
        BIGINT item_id FK
        UUID worker_id FK
        INTEGER attempt
        VARCHAR status
        BIGINT bytes_total
        BIGINT bytes_done
        VARCHAR checksum
        VARCHAR error_code
        DATETIME started_at
        DATETIME finished_at
    }
    events {
        BIGINT id PK
        DATETIME ts
        VARCHAR level
        VARCHAR component
        INTEGER job_id
        UUID worker_id
        INTEGER chunk_id
        BIGINT item_id
        VARCHAR op
        VARCHAR result
        VARCHAR error_code
        TEXT message
        JSONB data
    }
    files {
        BIGINT id PK
        BIGINT download_id FK
        TEXT storage_path
        BIGINT size
        VARCHAR mime
        VARCHAR checksum
        VARCHAR server_name
        DATETIME downloaded_at
    }
    items {
        BIGINT id PK
        INTEGER job_id FK
        BIGINT external_id
        VARCHAR status
        VARCHAR reason_code
        INTEGER http_status
        INTEGER attempts
        INTEGER chunk_id FK
        UUID worker_id FK
        DATETIME created_at
        DATETIME updated_at
    }
    job_workers {
        INTEGER job_id PK,FK
        UUID worker_id PK,FK
        INTEGER threads
        FLOAT rate_limit_rps
        BOOLEAN enabled
        DATETIME added_at
    }
    jobs {
        INTEGER id PK
        VARCHAR name
        VARCHAR state
        INTEGER attempt_no
        JSONB config
        BIGINT range_start
        BIGINT range_end
        BIGINT next_start
        INTEGER chunk_size
        INTEGER lease_seconds
        INTEGER desired_version
        VARCHAR stop_reason
        INTEGER created_by FK
        DATETIME created_at
        DATETIME updated_at
        DATETIME started_at
        DATETIME finished_at
    }
    media_metadata {
        BIGINT id PK
        BIGINT item_id FK
        TEXT title
        TEXT source_url
        TEXT download_url
        VARCHAR mime
        BIGINT size
        DATETIME discovered_at
        JSONB extra
    }
    range_chunks {
        INTEGER id PK
        INTEGER job_id FK
        BIGINT range_start
        BIGINT range_end
        BIGINT next_id
        VARCHAR status
        UUID leased_by FK
        DATETIME leased_at
        DATETIME lease_expires_at
        INTEGER attempt
        JSONB retry_ids
        DATETIME created_at
        DATETIME updated_at
    }
    roles {
        INTEGER id PK
        VARCHAR name
    }
    user_roles {
        INTEGER user_id PK,FK
        INTEGER role_id PK,FK
    }
    users {
        INTEGER id PK
        VARCHAR username
        VARCHAR password_hash
        BOOLEAN is_active
        DATETIME created_at
    }
    worker_metrics {
        BIGINT id PK
        UUID worker_id FK
        DATETIME ts
        FLOAT cpu_percent
        FLOAT load1
        BIGINT ram_total
        BIGINT ram_used
        BIGINT swap_used
        BIGINT disk_total
        BIGINT disk_free
        FLOAT disk_read_bps
        FLOAT disk_write_bps
        FLOAT net_in_bps
        FLOAT net_out_bps
        INTEGER open_files
        INTEGER connections
        FLOAT agent_uptime_s
        FLOAT ids_per_s
        BIGINT http_requests
        JSONB http_status
        BIGINT found
        INTEGER active_checks
        INTEGER active_downloads
        FLOAT download_bps
        FLOAT avg_check_ms
        FLOAT avg_download_s
        INTEGER queue_size
        BIGINT retries
        BIGINT final_errors
        FLOAT oldest_queue_age_s
        JSONB extra
    }
    workers {
        UUID id PK
        VARCHAR name
        VARCHAR host
        INTEGER ssh_port
        VARCHAR ssh_user
        VARCHAR ssh_key_ref
        VARCHAR auth_method
        VARCHAR storage_path
        FLOAT min_free_space_gb
        INTEGER threads
        FLOAT rate_limit_rps
        VARCHAR status
        VARCHAR agent_version
        VARCHAR enroll_token_hash
        VARCHAR token_hash
        VARCHAR last_addr
        DATETIME last_heartbeat_at
        JSONB resources
        JSONB desired
        INTEGER config_version
        DATETIME created_at
        DATETIME updated_at
    }
```

## Таблицы

### `audit_log`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `ts` | DATETIME | нет |  |
| `user_id` | INTEGER | да | → users.id |
| `actor` | VARCHAR | нет |  |
| `action` | VARCHAR | нет |  |
| `target_type` | VARCHAR | да |  |
| `target_id` | VARCHAR | да |  |
| `ip` | VARCHAR | да |  |
| `details` | JSONB | да |  |

Ограничения и индексы: INDEX `ix_audit_ts` (ts)

### `downloads`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `item_id` | BIGINT | нет | → items.id |
| `worker_id` | UUID | да | → workers.id |
| `attempt` | INTEGER | нет |  |
| `status` | VARCHAR | нет |  |
| `bytes_total` | BIGINT | да |  |
| `bytes_done` | BIGINT | нет |  |
| `checksum` | VARCHAR | да |  |
| `error_code` | VARCHAR | да |  |
| `started_at` | DATETIME | да |  |
| `finished_at` | DATETIME | да |  |

Ограничения и индексы: UNIQUE `uq_downloads_item_attempt` (item_id, attempt)

### `events`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `ts` | DATETIME | нет |  |
| `level` | VARCHAR | нет |  |
| `component` | VARCHAR | нет |  |
| `job_id` | INTEGER | да |  |
| `worker_id` | UUID | да |  |
| `chunk_id` | INTEGER | да |  |
| `item_id` | BIGINT | да |  |
| `op` | VARCHAR | да |  |
| `result` | VARCHAR | да |  |
| `error_code` | VARCHAR | да |  |
| `message` | TEXT | нет |  |
| `data` | JSONB | да |  |

Ограничения и индексы: INDEX `ix_events_job_ts` (job_id, ts); INDEX `ix_events_worker_ts` (worker_id, ts)

### `files`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `download_id` | BIGINT | нет | → downloads.id |
| `storage_path` | TEXT | нет |  |
| `size` | BIGINT | да |  |
| `mime` | VARCHAR | да |  |
| `checksum` | VARCHAR | да |  |
| `server_name` | VARCHAR | да |  |
| `downloaded_at` | DATETIME | да |  |

Ограничения и индексы: UNIQUE `uq_files_download_path` (download_id, storage_path)

### `items`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `job_id` | INTEGER | нет | → jobs.id |
| `external_id` | BIGINT | нет |  |
| `status` | VARCHAR | нет |  |
| `reason_code` | VARCHAR | да |  |
| `http_status` | INTEGER | да |  |
| `attempts` | INTEGER | нет |  |
| `chunk_id` | INTEGER | да | → range_chunks.id |
| `worker_id` | UUID | да | → workers.id |
| `created_at` | DATETIME | нет |  |
| `updated_at` | DATETIME | нет |  |

Ограничения и индексы: CHECK `ck_items_status`; UNIQUE `uq_items_job_external` (job_id, external_id); INDEX `ix_items_job_status` (job_id, status)

### `job_workers`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `job_id` | INTEGER | нет | PK → jobs.id |
| `worker_id` | UUID | нет | PK → workers.id |
| `threads` | INTEGER | да |  |
| `rate_limit_rps` | FLOAT | да |  |
| `enabled` | BOOLEAN | нет |  |
| `added_at` | DATETIME | нет |  |

### `jobs`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | INTEGER | нет | PK |
| `name` | VARCHAR | нет |  |
| `state` | VARCHAR | нет |  |
| `attempt_no` | INTEGER | нет |  |
| `config` | JSONB | нет |  |
| `range_start` | BIGINT | нет |  |
| `range_end` | BIGINT | да |  |
| `next_start` | BIGINT | нет |  |
| `chunk_size` | INTEGER | нет |  |
| `lease_seconds` | INTEGER | нет |  |
| `desired_version` | INTEGER | нет |  |
| `stop_reason` | VARCHAR | да |  |
| `created_by` | INTEGER | да | → users.id |
| `created_at` | DATETIME | нет |  |
| `updated_at` | DATETIME | нет |  |
| `started_at` | DATETIME | да |  |
| `finished_at` | DATETIME | да |  |

Ограничения и индексы: CHECK `ck_jobs_range_order`; CHECK `ck_jobs_range_start`; CHECK `ck_jobs_state`

### `media_metadata`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `item_id` | BIGINT | нет | → items.id |
| `title` | TEXT | да |  |
| `source_url` | TEXT | да |  |
| `download_url` | TEXT | да |  |
| `mime` | VARCHAR | да |  |
| `size` | BIGINT | да |  |
| `discovered_at` | DATETIME | да |  |
| `extra` | JSONB | да |  |

Ограничения и индексы: UNIQUE `None` (item_id)

### `range_chunks`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | INTEGER | нет | PK |
| `job_id` | INTEGER | нет | → jobs.id |
| `range_start` | BIGINT | нет |  |
| `range_end` | BIGINT | нет |  |
| `next_id` | BIGINT | нет |  |
| `status` | VARCHAR | нет |  |
| `leased_by` | UUID | да | → workers.id |
| `leased_at` | DATETIME | да |  |
| `lease_expires_at` | DATETIME | да |  |
| `attempt` | INTEGER | нет |  |
| `retry_ids` | JSONB | да |  |
| `created_at` | DATETIME | нет |  |
| `updated_at` | DATETIME | нет |  |

Ограничения и индексы: CHECK `ck_chunks_order`; CHECK `ck_chunks_status`; UNIQUE `uq_chunks_job_range` (job_id, range_start, range_end); INDEX `ix_chunks_lease` (job_id, status, lease_expires_at)

### `roles`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | INTEGER | нет | PK |
| `name` | VARCHAR | нет |  |

Ограничения и индексы: UNIQUE `None` (name)

### `user_roles`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `user_id` | INTEGER | нет | PK → users.id |
| `role_id` | INTEGER | нет | PK → roles.id |

### `users`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | INTEGER | нет | PK |
| `username` | VARCHAR | нет |  |
| `password_hash` | VARCHAR | нет |  |
| `is_active` | BOOLEAN | нет |  |
| `created_at` | DATETIME | нет |  |

Ограничения и индексы: UNIQUE `None` (username)

### `worker_metrics`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | BIGINT | нет | PK |
| `worker_id` | UUID | нет | → workers.id |
| `ts` | DATETIME | нет |  |
| `cpu_percent` | FLOAT | да |  |
| `load1` | FLOAT | да |  |
| `ram_total` | BIGINT | да |  |
| `ram_used` | BIGINT | да |  |
| `swap_used` | BIGINT | да |  |
| `disk_total` | BIGINT | да |  |
| `disk_free` | BIGINT | да |  |
| `disk_read_bps` | FLOAT | да |  |
| `disk_write_bps` | FLOAT | да |  |
| `net_in_bps` | FLOAT | да |  |
| `net_out_bps` | FLOAT | да |  |
| `open_files` | INTEGER | да |  |
| `connections` | INTEGER | да |  |
| `agent_uptime_s` | FLOAT | да |  |
| `ids_per_s` | FLOAT | да |  |
| `http_requests` | BIGINT | да |  |
| `http_status` | JSONB | да |  |
| `found` | BIGINT | да |  |
| `active_checks` | INTEGER | да |  |
| `active_downloads` | INTEGER | да |  |
| `download_bps` | FLOAT | да |  |
| `avg_check_ms` | FLOAT | да |  |
| `avg_download_s` | FLOAT | да |  |
| `queue_size` | INTEGER | да |  |
| `retries` | BIGINT | да |  |
| `final_errors` | BIGINT | да |  |
| `oldest_queue_age_s` | FLOAT | да |  |
| `extra` | JSONB | да |  |

Ограничения и индексы: INDEX `ix_worker_metrics_worker_ts` (worker_id, ts)

### `workers`

| Колонка | Тип | Null | Ключ / ссылка |
|---|---|---|---|
| `id` | UUID | нет | PK |
| `name` | VARCHAR | нет |  |
| `host` | VARCHAR | нет |  |
| `ssh_port` | INTEGER | нет |  |
| `ssh_user` | VARCHAR | да |  |
| `ssh_key_ref` | VARCHAR | да |  |
| `auth_method` | VARCHAR | нет |  |
| `storage_path` | VARCHAR | нет |  |
| `min_free_space_gb` | FLOAT | нет |  |
| `threads` | INTEGER | да |  |
| `rate_limit_rps` | FLOAT | да |  |
| `status` | VARCHAR | нет |  |
| `agent_version` | VARCHAR | да |  |
| `enroll_token_hash` | VARCHAR | да |  |
| `token_hash` | VARCHAR | да |  |
| `last_addr` | VARCHAR | да |  |
| `last_heartbeat_at` | DATETIME | да |  |
| `resources` | JSONB | да |  |
| `desired` | JSONB | да |  |
| `config_version` | INTEGER | нет |  |
| `created_at` | DATETIME | нет |  |
| `updated_at` | DATETIME | нет |  |

Ограничения и индексы: UNIQUE `None` (name); CHECK `ck_workers_status`

