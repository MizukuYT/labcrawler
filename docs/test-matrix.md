# Матрица проверки требований

Каждая строка ссылается на реальный тест в формате `файл::тест`; тест `tests/unit/test_docs.py` проверяет, что все
ссылки существуют. Запуск: `pytest` (модульные, интеграционные, отказоустойчивость), `pytest -m docker` (развёртывание),
`pytest -m load` (нагрузка).

## 1. Раздел 20 спецификации: требуемые тесты

### Модульные тесты

| Требование | Тесты |
|---|---|
| Разбор диапазона | `tests/unit/test_ranges.py::test_parse_valid`, `tests/unit/test_ranges.py::test_parse_invalid`, `tests/unit/test_ranges.py::test_cli_variant` |
| Проверка границ | `tests/unit/test_ranges.py::test_parse_invalid`, `tests/unit/test_config.py::test_bad_range`, `tests/unit/test_config.py::test_bad_server_fields` |
| Разбиение на блоки | `tests/unit/test_chunks.py::test_finite_split`, `tests/unit/test_chunks.py::test_no_gaps_no_overlap`, `tests/unit/test_chunks.py::test_open_range_progression` |
| Расчёт повторных попыток | `tests/unit/test_retry.py::test_exponential_without_jitter`, `tests/unit/test_retry.py::test_retry_after_http_date`, `tests/unit/test_checker.py::test_503_retries_then_failed` |
| Нормализация имён | `tests/unit/test_paths.py::test_sanitize_title`, `tests/unit/test_paths.py::test_safe_extension` |
| Проверка путей | `tests/unit/test_paths.py::test_traversal_rejected`, `tests/unit/test_paths.py::test_symlink_escape`, `tests/unit/test_paths.py::test_is_inside_pure_posix_and_windows` |
| Переходы между статусами | `tests/unit/test_states.py::test_happy_paths`, `tests/unit/test_states.py::test_every_pair_outside_table_is_invalid`, `tests/unit/test_states.py::test_item_transitions`, `tests/unit/test_states.py::test_merge_status_idempotent_and_monotonic` |
| Прогресс и оставшееся время | `tests/unit/test_progress.py::test_eta`, `tests/unit/test_progress.py::test_progress_ratio` |

### Интеграционные тесты

| Требование | Тесты |
|---|---|
| Регистрация агента | `tests/integration/test_workers_api.py::test_register_is_one_time_and_does_not_leak`, `tests/integration/test_auth.py::test_agent_token_lifecycle` |
| Выдача блока | `tests/integration/test_leasing.py::test_concurrent_leases_are_unique_and_cover_range`, `tests/integration/test_workers_api.py::test_lease_flow_and_max_two_active_chunks` |
| Продление аренды | `tests/integration/test_leasing.py::test_renew_extends_from_db_time`, `tests/integration/test_leasing.py::test_checkpoint_monotonic_and_bounds` |
| Возврат блока после отказа | `tests/integration/test_leasing.py::test_expired_lease_reassigned_keeps_checkpoint`, `tests/integration/test_leasing.py::test_reap_expired_requeues`, `tests/integration/test_agent_runner.py::test_agent_crash_block_reassigned` |
| Сохранение результата | `tests/integration/test_ingest.py::test_resending_same_batch_creates_no_duplicates`, `tests/integration/test_ingest.py::test_downloading_progress_then_completion_single_download_row` |
| Продолжение загрузки | `tests/integration/test_downloader.py::test_resume_after_connection_drop`, `tests/integration/test_downloader.py::test_verified_partial_part_is_resumed`, `tests/integration/test_agent_runner.py::test_partial_download_survives_agent_crash` |
| Повторная отправка одного результата | `tests/integration/test_ingest.py::test_resending_same_batch_creates_no_duplicates`, `tests/fault/test_faults.py::test_duplicate_messages_do_not_create_duplicates` |
| Восстановление координатора | `tests/integration/test_recovery.py::test_coordinator_restart_mid_job_loses_nothing`, `tests/integration/test_recovery.py::test_startup_recovery_requeues_and_settles` |

### Нагрузочные тесты (`pytest -m load`; отчёт — [load-report.md](load-report.md))

| Требование | Тест |
|---|---|
| Большое число идентификаторов; десятки агентов | `tests/load/test_load.py::test_large_range_with_dozens_of_agents` |
| Сотни параллельных потоков | `tests/load/test_load.py::test_hundreds_of_parallel_threads` |
| Медленные HTTP-ответы | `tests/load/test_load.py::test_slow_http_responses` |
| Большое число отсутствующих идентификаторов | `tests/load/test_load.py::test_mostly_missing_ids` |
| Ограничение внешнего сервиса | `tests/load/test_load.py::test_external_service_rate_limit` |
| Одновременная загрузка больших файлов | `tests/load/test_load.py::test_simultaneous_big_downloads` |

### Тесты отказоустойчивости

| Требование | Тест |
|---|---|
| Принудительное завершение агента | `tests/fault/test_faults.py::test_kill9_agent_process_block_recovers_within_bound` |
| Обрыв сети (агент↔координатор, агент↔сервис) | `tests/integration/test_recovery.py::test_coordinator_restart_mid_job_loses_nothing`, `tests/fault/test_faults.py::test_target_outage_short_is_absorbed_and_long_needs_retry_failed`, `tests/integration/test_downloader.py::test_resume_after_connection_drop` |
| Переполнение диска | `tests/fault/test_faults.py::test_disk_full_during_download_then_recovery`, `tests/integration/test_agent_runner.py::test_low_disk_agent_receives_no_blocks`, `tests/integration/test_downloader.py::test_disk_low_creates_no_files` |
| Перезапуск базы данных | `tests/fault/test_faults.py::test_postgres_restart_does_not_lose_confirmed_progress`, `tests/integration/test_recovery.py::test_database_outage_returns_503_with_retry_after` |
| Перезапуск координатора | `tests/integration/test_recovery.py::test_coordinator_restart_mid_job_loses_nothing` |
| Повреждение временного файла | `tests/integration/test_downloader.py::test_corruption_inside_verified_prefix_restarts`, `tests/integration/test_downloader.py::test_unverified_part_without_checkpoint_is_discarded`, `tests/integration/test_downloader.py::test_corrupted_longer_part_is_discarded` |
| Истечение аренды во время обработки | `tests/fault/test_faults.py::test_frozen_agent_loses_lease_and_cannot_corrupt_data`, `tests/integration/test_ingest.py::test_stale_agent_is_rejected_and_data_untouched` |
| Изменение IP-адреса сервера; дублирование сообщений | `tests/fault/test_faults.py::test_server_ip_change_keeps_identity`, `tests/fault/test_faults.py::test_duplicate_messages_do_not_create_duplicates` |

Управляемый mock-сервис (200/404/403/429/500, задержки, обрывы, файлы разных размеров, Range, HLS в формате реального
сервиса и режимы шифрование/прямой эфир/403): `tests/integration/test_mock.py`.

### Политика загрузки `open_streams` (HLS, раздел 7 и критерий 16)

| Что проверяется | Тесты |
|---|---|
| Разбор плейлистов реального формата (мастер, видео/звук отдельно, EXT-X-MAP, BYTERANGE) | `tests/unit/test_hls.py::test_master_variants_and_audio`, `tests/unit/test_hls.py::test_media_byteranges_and_init`, `tests/unit/test_hls.py::test_byterange_without_offset_continues_previous_range` |
| План потока читает только текстовые плейлисты | `tests/integration/test_hls_download.py::test_open_stream_is_planned_without_touching_segments`, `tests/unit/test_hls.py::test_only_text_playlists_are_fetched` |
| Полная загрузка: дорожки, SHA-256, metadata.json | `tests/integration/test_hls_download.py::test_full_hls_download_tracks_checksums_and_metadata` |
| Перепаковка `ffmpeg -c copy` и запасной вариант | `tests/integration/test_hls_download.py::test_mux_invoked_with_copy_and_no_shell`, `tests/integration/test_hls_download.py::test_ffmpeg_failure_falls_back_to_separate_tracks` |
| Докачка с контрольной точки; повреждённый префикс | `tests/integration/test_hls_download.py::test_resume_after_cancel_continues_from_checkpoint`, `tests/integration/test_hls_download.py::test_corrupted_prefix_is_not_resumed` |
| 401/403: один запрос, без повторов и обходов | `tests/integration/test_hls_download.py::test_forbidden_master_is_forbidden_with_single_request`, `tests/integration/test_hls_download.py::test_forbidden_segments_stop_without_retries`, `tests/unit/test_hls.py::test_master_status_codes_never_bypass` |
| Шифрование, DRM, прямой эфир — отказ без скачивания | `tests/integration/test_hls_download.py::test_unsuitable_streams_are_skipped_without_downloading`, `tests/unit/test_hls.py::test_protected_and_live_are_skipped_not_downloaded` |
| Подмена заголовков не выполняется | `tests/integration/test_hls_download.py::test_no_spoofed_headers_are_sent` |
| Чужие хосты блокируются | `tests/integration/test_hls_download.py::test_download_host_outside_whitelist_is_blocked` |
| Политика `explicit_only` по-прежнему пропускает | `tests/integration/test_hls_download.py::test_explicit_only_policy_still_skips` |
| Сквозной сценарий через агентов | `tests/integration/test_agent_runner.py::test_open_streams_policy_downloads_hls_through_agents` |

## 2. Раздел 21: критерии приёмки

| № | Критерий | Где проверяется |
|---|---|---|
| 1 | Все форматы диапазона | `tests/unit/test_ranges.py::test_parse_valid`, `tests/integration/test_jobs_api.py::test_invalid_range_and_config`, `tests/unit/test_config.py::test_range_forms` |
| 2 | ≥ 3 рабочих сервера | `tests/integration/test_agent_runner.py::test_three_agents_split_work_dynamically`, `tests/integration/test_compose_smoke.py::test_stack_is_healthy_over_tls_with_three_online_agents` |
| 3 | Динамическая выдача, нет простоя | `tests/integration/test_leasing.py::test_concurrent_leases_are_unique_and_cover_range`, `tests/integration/test_agent_runner.py::test_three_agents_split_work_dynamically` |
| 4 | Потоки глобально и индивидуально | `tests/unit/test_config.py::test_individual_threads_override_global`, `tests/integration/test_agent_runner.py::test_threads_change_on_the_fly` |
| 5 | Нет дублей записей и файлов | `tests/integration/test_ingest.py::test_resending_same_batch_creates_no_duplicates`, `tests/integration/test_schema.py::test_items_unique`, `tests/fault/test_faults.py::test_duplicate_messages_do_not_create_duplicates` |
| 6 | Блок отключённого агента уходит другому | `tests/integration/test_agent_runner.py::test_agent_crash_block_reassigned`, `tests/fault/test_faults.py::test_kill9_agent_process_block_recovers_within_bound` |
| 7 | Восстановление координатора | `tests/integration/test_recovery.py::test_coordinator_restart_mid_job_loses_nothing` |
| 8 | Докачка или безопасный перезапуск | `tests/integration/test_downloader.py::test_resume_after_connection_drop`, `tests/integration/test_downloader.py::test_server_without_range_restarts_from_zero` |
| 9 | Нет места — нет новых заданий | `tests/integration/test_workers_api.py::test_low_disk_stops_leasing_and_logs_once`, `tests/unit/test_balancer.py::test_denials` |
| 10 | UI: прогресс, скорость, загрузки, метрики | `tests/integration/test_web.py::test_dashboard_fragment_contains_all_required_metrics`, `tests/integration/test_web.py::test_workers_fragment_shows_everything_from_section_11_2` |
| 11 | Запуск, пауза, возобновление, остановка | `tests/integration/test_jobs_api.py::test_lifecycle_and_audit`, `tests/integration/test_agent_runner.py::test_soft_pause_releases_prefetched_and_finishes_current`, `tests/integration/test_agent_runner.py::test_stop_then_resume_keeps_checkpoints` |
| 12 | Ошибки классифицируются, журнал | `tests/unit/test_checker.py::test_preflight_decisions`, `tests/integration/test_web.py::test_logs_page_filters` |
| 13 | 429 снижает частоту запросов | `tests/unit/test_ratelimit.py::test_storm_of_429_cuts_rate`, `tests/integration/test_agent_runner.py::test_429_storm_lowers_request_rate`, `tests/load/test_load.py::test_external_service_rate_limit` |
| 14 | SSH: роли и журналирование | `tests/integration/test_ssh_gateway.py::test_only_administrators_can_connect`, `tests/integration/test_ssh_gateway.py::test_dangerous_command_blocked_and_never_reaches_server`, `tests/integration/test_ssh_gateway.py::test_session_runs_commands_and_is_audited` |
| 15 | Секреты не в коде, API и журналах | `tests/integration/test_ssh_gateway.py::test_no_secrets_in_frames_audit_events_or_api`, `tests/unit/test_logging.py::test_secrets_never_reach_log_output`, `tests/unit/test_secrets.py::test_secret_never_printed`, `tests/integration/test_workers_api.py::test_register_is_one_time_and_does_not_leak` |
| 16 | Нет обхода авторизации и ограничений | `tests/unit/test_checker.py::test_real_format_without_download_permission_is_skipped`, `tests/unit/test_checker.py::test_403_is_forbidden_with_single_request`, `tests/integration/test_hls_download.py::test_forbidden_segments_stop_without_retries`, `tests/integration/test_hls_download.py::test_no_spoofed_headers_are_sent` |
| 17 | Обязательные модульные и интеграционные тесты проходят | полный прогон `pytest` (см. итог в [limitations.md](limitations.md) и в отчёте) |

## 3. Review Focus плана (непокрытые спецификацией входы)

| Вход | Тест |
|---|---|
| Устаревший агент после потери аренды | `tests/integration/test_ingest.py::test_stale_agent_is_rejected_and_data_untouched`, `tests/integration/test_leasing.py::test_fencing_rejects_stale_agent` |
| Редирект на чужой/внутренний хост | `tests/unit/test_checker.py::test_redirect_to_foreign_host_blocked` |
| 200 OK, но вёрстка изменилась | `tests/unit/test_checker.py::test_layout_change_is_parse_error_not_not_found` |
| Странный ввод диапазона | `tests/unit/test_ranges.py::test_parse_invalid` |
| Опасное название материала | `tests/integration/test_downloader.py::test_hostile_title_does_not_affect_paths`, `tests/unit/test_paths.py::test_sanitize_title` |

## 4. Раздел 22: состав сдаваемых материалов

| Материал | Где |
|---|---|
| Исходный код координатора, агента, веб-интерфейса | `coordinator/`, `agent/`, `coordinator/lc_coordinator/web/`, общий код `common/`, mock `mock/` |
| Схема БД и миграции | [db-schema.md](db-schema.md) (ER-диаграмма, генерируется из моделей), `coordinator/lc_coordinator/models.py`, `coordinator/lc_coordinator/migrations/versions/` |
| Описание API | [api.md](api.md), [api-reference.md](api-reference.md), [openapi.json](openapi.json) |
| Конфигурация развёртывания | `deploy/compose.demo.yml`, `deploy/Dockerfile`, `deploy/caddy/Caddyfile`, `docker-compose.yml` (БД для тестов) |
| Инструкции по установке | [install.md](install.md) |
| Руководство оператора | [operator-guide.md](operator-guide.md) |
| Описание архитектуры | [architecture.md](architecture.md) |
| Диаграмма компонентов | [diagrams/components.md](diagrams/components.md) |
| Диаграмма последовательности выдачи блока | [diagrams/lease-sequence.md](diagrams/lease-sequence.md) |
| Диаграмма состояний задания | [diagrams/job-states.md](diagrams/job-states.md) |
| Тесты | `tests/` |
| Отчёт о нагрузочном тестировании | [load-report.md](load-report.md) |
| Ограничения и известные проблемы | [limitations.md](limitations.md) |
| Демонстрационный сценарий отказа сервера | [demo-failover.md](demo-failover.md), `scripts/demo.py` |
