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
| Повторная отправка одного результата | `tests/integration/test_ingest.py::test_resending_same_batch_creates_no_duplicates`, `tests/fault/test_faults.py::test_duplicate_messages_do_not_create_duplicates`, `tests/integration/test_reconcile.py::test_stray_copy_left_by_a_crashed_agent_is_removed_after_restart`, `tests/integration/test_reconcile.py::test_duplicates_are_only_materials_completed_by_another_server`, `tests/integration/test_reconcile.py::test_reconcile_runs_by_itself_after_start` |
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

## 3а. Раздел 24: дополнительные задания повышенной сложности → тесты

| № | Пункт | Тесты |
|---|---|---|
| 1 | Адаптивный размер блоков | `tests/integration/test_extensions_e2e.py::test_adaptive_chunks_follow_server_speed` |
| 2 | Автомасштабирование агентов | `tests/integration/test_autoscale_service.py::test_scale_up_when_eta_exceeds_threshold`, `tests/integration/test_autoscale_service.py::test_scale_down_returns_idle_dynamic_server_to_standby_never_the_base`, `tests/integration/test_autoscale_service.py::test_provisioning_asks_orchestrator_with_fresh_enrollment_token`, `tests/integration/test_autoscale_service.py::test_hook_hosts_must_be_allow_listed`, `tests/integration/test_extensions_e2e.py::test_autoscale_promotes_standby_server_when_eta_is_long` |
| 3 | Раздельные очереди проверки и скачивания | `tests/integration/test_extensions_e2e.py::test_downloads_do_not_block_checks_and_queue_is_visible`, `tests/integration/test_extensions_e2e.py::test_download_workers_resize_on_the_fly`, `tests/unit/test_agent_extensions.py::test_work_queue_fifo_age_front_and_drop` |
| 4 | Репликация в объектное хранилище | `tests/integration/test_extensions_e2e.py::test_files_are_replicated_to_directory_store_and_reported`, `tests/integration/test_extensions_e2e.py::test_replication_delete_local_keeps_metadata_only`, `tests/integration/test_extensions_e2e.py::test_bad_replication_target_does_not_break_the_job`, `tests/integration/test_replication_s3.py::test_large_file_goes_through_multipart_with_checksum_metadata`, `tests/integration/test_replication_s3.py::test_agents_replicate_completed_files_to_s3_and_coordinator_knows_where`, `tests/unit/test_agent_extensions.py::test_dir_store_copies_verifies_and_blocks_traversal` |
| 5 | Дедупликация по контрольной сумме | `tests/integration/test_extensions_e2e.py::test_identical_files_are_hardlinked_and_marked_as_duplicates`, `tests/integration/test_extensions_e2e.py::test_dedup_off_keeps_independent_copies`, `tests/unit/test_agent_extensions.py::test_corrupted_original_is_never_linked_and_index_is_repaired`, `tests/unit/test_agent_extensions.py::test_original_outside_storage_is_not_trusted`, `tests/unit/test_agent_extensions.py::test_reference_replaces_data_with_pointer_and_keeps_metadata` |
| 6 | Квоты на задания и пользователей | `tests/integration/test_quotas.py::test_active_jobs_limit_denies_with_403_and_logs_denial`, `tests/integration/test_quotas.py::test_ids_per_job_limit_and_open_range_needs_explicit_cap`, `tests/integration/test_quotas.py::test_running_jobs_limit_checked_on_start_and_resume`, `tests/integration/test_quotas.py::test_job_byte_limit_stops_job_with_reason`, `tests/integration/test_quotas.py::test_user_byte_quota_counts_all_jobs_of_the_user_and_ignores_duplicates`, `tests/integration/test_quotas.py::test_quota_api_is_admin_only_and_validated` |
| 7 | Автоматическое обновление агентов | `tests/integration/test_rollout.py::test_agent_downloads_verifies_stages_and_restarts_itself`, `tests/integration/test_rollout.py::test_rolling_update_goes_one_server_at_a_time_and_finishes`, `tests/integration/test_rollout.py::test_rollout_stops_when_updated_agent_does_not_come_back`, `tests/integration/test_rollout.py::test_corrupted_package_is_never_executed_and_agent_keeps_working`, `tests/unit/test_updater.py::test_rollback_after_unconfirmed_attempts`, `tests/unit/test_updater.py::test_offer_must_be_signed_with_the_workers_key`, `tests/unit/test_bundle.py::test_unsafe_archives_are_rejected`, `tests/integration/test_deploy_real_ssh.py::test_agent_is_installed_over_ssh_works_updates_itself_and_rolls_back` |
| 8 | Распределённая трассировка | `tests/integration/test_extensions_e2e.py::test_signed_and_traced_run_end_to_end`, `tests/integration/test_extensions_e2e.py::test_trace_sampling_zero_disables_spans`, `tests/unit/test_tracing.py::test_traceparent_roundtrip`, `tests/integration/test_web_extensions.py::test_trace_pages_render_waterfall_without_inline_styles_or_scripts` |
| 9 | Уведомления по почте и в мессенджер | `tests/integration/test_notifications.py::test_webhook_formats_and_signature`, `tests/integration/test_notifications.py::test_telegram_message`, `tests/integration/test_notifications.py::test_email_via_smtp`, `tests/integration/test_notifications.py::test_failed_delivery_is_retried_with_backoff_then_gives_up`, `tests/integration/test_notifications.py::test_collect_filters_by_level_and_operation_and_is_idempotent`, `tests/integration/test_notifications.py::test_channel_api_admin_only_and_never_returns_secret_values` |
| 10 | Высокая доступность координатора | `tests/integration/test_ha.py::test_exactly_one_leader_among_three_nodes`, `tests/integration/test_ha.py::test_leader_crash_releases_lock_and_follower_takes_over`, `tests/integration/test_ha.py::test_api_is_stateless_across_instances`, `tests/integration/test_ha.py::test_two_live_coordinators_failover_of_background_work` |
| 11 | Прогноз заполнения дисков | `tests/unit/test_forecast.py::test_declining_disk_gives_eta_to_reserve_and_to_full`, `tests/integration/test_forecast_api.py::test_worker_api_exposes_forecast`, `tests/integration/test_forecast_api.py::test_alert_opens_when_reserve_will_be_exhausted_soon_and_closes_when_it_recovers`, `tests/integration/test_forecast_api.py::test_lease_is_paused_when_disk_will_be_full_within_seconds` |
| 12 | Автоматическое управление пропускной способностью | `tests/unit/test_bandwidth.py::test_fair_shares_invariants`, `tests/unit/test_bandwidth.py::test_aimd_decreases_on_429_and_respects_floor`, `tests/unit/test_bandwidth.py::test_byte_limiter_holds_average_rate`, `tests/integration/test_forecast_api.py::test_server_using_less_than_its_share_donates_the_rest`, `tests/integration/test_extensions_e2e.py::test_bandwidth_cap_is_applied_and_limits_throughput` |
| 13 | Подписанные служебные сообщения | `tests/unit/test_signing.py::test_any_tampering_is_rejected`, `tests/integration/test_signing_api.py::test_required_mode_rejects_unsigned_and_accepts_signed_with_signed_response`, `tests/integration/test_signing_api.py::test_replayed_and_tampered_requests_are_rejected`, `tests/integration/test_signing_api.py::test_token_rotation_invalidates_old_key`, `tests/integration/test_signing_api.py::test_client_rejects_tampered_unsigned_and_foreign_responses` |
| — | Установка агента по SSH на настоящем сервере | `tests/integration/test_deploy_real_ssh.py::test_agent_is_installed_over_ssh_works_updates_itself_and_rolls_back`, `tests/integration/test_ssh_gateway.py::test_deploy_never_puts_token_into_commands_and_quotes_input`, `tests/integration/test_ssh_gateway.py::test_deploy_refuses_when_installed_code_does_not_match_the_build` |

Демонстрация всех 13 пунктов на стенде Docker: `python scripts/demo_advanced.py` (шаги A01–A15).

## 3б. Исправления финальной проверки → тесты

| Что исправлено | Тест |
|---|---|
| Повторы предварительной проверки файла (HEAD): сетевая ошибка, 503, 429 с `Retry-After`; 403 без повторов | `tests/unit/test_checker.py::test_head_network_error_is_retried_then_queued`, `::test_head_503_is_retried_then_queued`, `::test_head_429_waits_for_retry_after_then_queued`, `::test_head_persistent_network_error_ends_failed_after_the_retry_limit`, `::test_head_403_is_not_retried` |
| Очистка осиротевших недокачанных файлов после гибели агента | `tests/unit/test_stale_parts.py::test_orphaned_part_is_removed_but_busy_fresh_and_completed_items_are_kept`, `tests/integration/test_reconcile.py::test_orphaned_part_file_is_removed_by_the_agent_itself` |
| Установка агента: при выдаче токена регистрации сбрасывается старая регистрация; обновление без токена её сохраняет | `tests/integration/test_ssh_gateway.py::test_deploy_never_puts_token_into_commands_and_quotes_input`, `::test_update_without_enrollment_token_keeps_agent_registration` |
| Балансировка (раздел 6.3): пороги скорости диска и сети | `tests/integration/test_workers_api.py::test_disk_io_and_network_load_pause_leasing` |
| Интерфейс: настоящее имя хоста и IP сервера | `tests/unit/test_sysmetrics.py::test_sample_reports_real_hostname_and_own_address`, `tests/integration/test_web.py::test_servers_show_real_hostname_and_address` |
| 402 Payment Required — доступ ограничен, без повторов и обхода | `tests/unit/test_retry.py::test_classify` (параметр 402) |
| Стенд только с настоящими серверами (`--agents 0`) | `tests/integration/test_cli_demo.py::test_zero_agents_profile_creates_only_users_for_real_servers` |
| Простой интерфейс: добавление сервера и задание без YAML, подключение сервера из реестра к идущему заданию | `tests/integration/test_web.py::test_simple_add_server_and_job_without_yaml`, `tests/integration/test_web.py::test_api_post_workers_registers_server` |
| Понятный интерфейс: русские статусы с кодом ТЗ в подсказке, кнопки на панели, быстрые фильтры результатов | `tests/integration/test_web.py::test_statuses_are_shown_in_russian_with_spec_code_in_tooltip`, `tests/integration/test_web.py::test_dashboard_has_controls_and_next_step_hint_for_operator`, `tests/integration/test_web.py::test_menu_keeps_log_and_audit_visible_and_results_have_quick_filters` |
| Повторный запуск стенда не плодит пробное задание | `tests/integration/test_cli_demo.py::test_restarting_the_stand_does_not_duplicate_the_demo_job` |
| Библиотека: список, просмотр с перемоткой (Range), скачивание, удаление, роли, безопасность путей из базы | `tests/integration/test_library.py::test_library_lists_downloaded_files_with_role_based_actions`, `tests/integration/test_library.py::test_media_streams_with_range_support`, `tests/integration/test_library.py::test_delete_removes_files_hides_entry_and_is_audited`, `tests/integration/test_library.py::test_path_from_database_is_never_trusted`, `tests/integration/test_library.py::test_unreachable_server_and_missing_file_give_readable_errors` |
| Темы оформления: светлая, тёмная, «Сакура» | `tests/integration/test_library.py::test_theme_is_chosen_on_the_server_and_remembered_in_a_cookie` |
| Простое задание: размер блока подбирается по диапазону, чтобы работали все серверы | `tests/integration/test_web.py::test_simple_job_splits_a_small_range_into_blocks_for_every_server` |
| Страница kinescope с необычной формой данных (poster строкой и т.п.) не роняет блок | `tests/unit/test_parser_kinescope.py::test_poster_may_be_a_string_object_or_junk`, `tests/unit/test_parser_kinescope.py::test_unexpected_shapes_of_nested_fields_do_not_raise` |
| Пустой плейлист записи эфира — пропуск (`skipped`), а не окончательная ошибка | `tests/unit/test_hls.py::test_empty_master_playlist_is_skipped_as_unavailable_stream_not_a_parse_error` |
| Тяжёлая работа с файлом (SHA-256, fsync) не блокирует цикл событий агента: heartbeat не опаздывает, сервер не мигает «нет связи» | `tests/unit/test_agent_chunk.py::test_heavy_file_work_does_not_block_the_event_loop` |
| Сайт без JavaScript: формы, мост форм, подтверждение без скриптов, токены не в адресе, команда по SSH с политикой и аудитом | `tests/integration/test_nojs.py::test_html_form_creates_a_job_and_redirects_with_a_message`, `tests/integration/test_nojs.py::test_form_without_or_with_wrong_csrf_is_rejected`, `tests/integration/test_nojs.py::test_job_buttons_work_as_plain_forms_and_stop_asks_for_confirmation`, `tests/integration/test_nojs.py::test_every_page_is_script_free`, `tests/integration/test_nojs.py::test_ssh_console_connects_only_on_button_runs_commands_in_a_session_and_is_audited`, `tests/integration/test_library.py::test_watch_page_plays_with_plain_video_tag_and_separate_audio`, `tests/integration/test_web.py::test_refresh_interval_is_at_most_5_seconds` |

## 4. Раздел 22: состав сдаваемых материалов

| Материал | Где |
|---|---|
| Исходный код координатора, агента, веб-интерфейса | `coordinator/`, `agent/`, `coordinator/lc_coordinator/web/`, общий код `common/`, mock `mock/` |
| Дополнительные задания (раздел 24) | [advanced-features.md](advanced-features.md), `scripts/demo_advanced.py` |
| Схема БД и миграции | [db-schema.md](db-schema.md) (ER-диаграмма, генерируется из моделей), `coordinator/lc_coordinator/models.py`, `coordinator/lc_coordinator/migrations/versions/` |
| Описание API | [api.md](api.md), [api-reference.md](api-reference.md), [openapi.json](openapi.json) |
| Конфигурация развёртывания | `deploy/compose.demo.yml`, `deploy/compose.vm.yml` (стенд с настоящими серверами), `deploy/Dockerfile`, `deploy/caddy/Caddyfile`, `docker-compose.yml` (БД для тестов) |
| Инструкции по установке | [install.md](install.md) |
| Руководство оператора | [operator-guide.md](operator-guide.md) |
| Описание архитектуры | [architecture.md](architecture.md) |
| Диаграмма компонентов | [diagrams/components.md](diagrams/components.md) |
| Диаграмма последовательности выдачи блока | [diagrams/lease-sequence.md](diagrams/lease-sequence.md) |
| Диаграмма состояний задания | [diagrams/job-states.md](diagrams/job-states.md) |
| Тесты | `tests/` |
| Отчёт о нагрузочном тестировании | [load-report.md](load-report.md) |
| Ограничения и известные проблемы | [limitations.md](limitations.md) |
| Демонстрационный сценарий отказа сервера | [demo-failover.md](demo-failover.md), `scripts/demo.py`; на настоящих серверах — [real-servers-demo.md](real-servers-demo.md), `scripts/vm_demo.py` |
