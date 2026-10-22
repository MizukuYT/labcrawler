"""Русские подписи к кодам состояний для интерфейса. Сами коды (из ТЗ) остаются в API, базе и всплывающей подсказке."""
from __future__ import annotations

LABELS: dict[str, str] = {
    # состояния задания (раздел 19)
    "created": "создано", "validating": "проверка", "running": "работает", "pausing": "ставится на паузу",
    "paused": "на паузе", "stopping": "останавливается", "stopped": "остановлено", "completed": "завершено", "failed": "ошибка",
    # состояние сервера
    "registered": "ждёт агента", "online": "на связи", "offline": "нет связи", "disabled": "отключён",
    # статусы идентификаторов (раздел 7)
    "pending": "ожидает", "checking": "проверяется", "not_found": "нет материала", "found": "найден",
    "download_queued": "в очереди загрузки", "downloading": "загружается", "skipped": "пропущен по политике",
    "forbidden": "доступ запрещён", "rate_limited": "ограничение сервиса", "retry_wait": "ждёт повтора",
    "cancelled": "отменён",
    # предупреждения (раздел 12)
    "worker_unreachable": "сервер недоступен", "heartbeat_lost": "нет heartbeat", "low_disk": "мало места на диске",
    "high_cpu_ram": "высокая загрузка CPU/RAM", "error_rate": "рост числа ошибок", "many_429": "много ответов 429",
    "job_stalled": "задание не продвигается", "speed_drop": "резко упала скорость",
    "agent_version_mismatch": "версия агента не совпадает", "parse_error_rate": "ошибки разбора страниц",
    "disk_forecast": "диск скоро заполнится",
    # почему серверу не выдаются блоки (раздел 6.3)
    "disk_unknown": "свободное место неизвестно", "overloaded": "сервер перегружен", "error_storm": "много ошибок",
    "download_backlog": "очередь загрузок полна", "disk_io": "диск перегружен", "network": "сеть перегружена",
    "no_threads": "нет свободных потоков",
    # уровни журнала
    "INFO": "инфо", "WARN": "внимание", "WARNING": "внимание", "ERROR": "ошибка", "ALERT": "тревога", "DEBUG": "отладка",
}


# одинаковые коды у задания и у идентификатора значат разное
ITEM_LABELS = {"completed": "загружен", "failed": "окончательная ошибка"}


def ru(code, kind: str = "") -> str:
    """Русская подпись кода (kind="item" — для статусов идентификаторов); неизвестный код показывается как есть."""
    if code is None:
        return "—"
    c = str(code)
    if kind == "item" and c in ITEM_LABELS:
        return ITEM_LABELS[c]
    return LABELS.get(c, c)


REASONS: dict[str, str] = {
    "network_error": "сетевая ошибка", "preflight_network_error": "сетевая ошибка при проверке файла",
    "rate_limited": "сервис ограничил запросы (429)", "retries_exhausted": "исчерпаны повторы",
    "parse_error": "не удалось разобрать страницу", "unknown": "неизвестная ошибка",
    "stream_forbidden": "поток закрыт (401/403)", "stream_missing": "видеопоток не найден",
    "protected_stream": "защищено (шифрование/DRM) — не скачиваем", "live_stream": "прямой эфир — не скачиваем",
    "hls_parse_error": "ошибка разбора потока", "hls_http_error": "ошибка загрузки потока",
    "bad_mime": "не видеофайл", "download_host_blocked": "ссылка на чужой сайт заблокирована",
    "download_not_allowed": "скачивание не разрешено сервисом", "empty": "пустой ответ",
    "redirect_blocked": "переадресация на чужой сайт заблокирована", "too_many_redirects": "слишком много переадресаций",
    "user_stop": "остановлено пользователем", "parse_error_rate": "ошибки разбора страниц",
}


def reason(code) -> str:
    """Причина результата по-русски: http_404 -> «HTTP 404», остальное — по справочнику."""
    if not code:
        return ""
    c = str(code)
    if c.startswith("http_") and c[5:].isdigit():
        return f"HTTP {c[5:]}"
    return REASONS.get(c, c)
