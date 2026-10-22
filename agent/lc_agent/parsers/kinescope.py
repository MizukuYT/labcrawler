"""Разбор страницы материала kinescope.io (формат снят 2026-10-11).

Источники данных на странице:
  * `var playerOptions = {...};`  — название, UUID, длительность, качества, ссылки HLS (только метаданные);
  * `<script type="application/ld+json">` — запасной источник названия/длительности;
  * `<title>` — запасной источник названия;
  * расширение mock: `<script type="application/json" id="mock-download">` — явное разрешение скачивания и
    прямая ссылка на файл. На реальной странице такого блока нет, поэтому `download_allowed=False`.

HLS-ссылка НЕ является разрешением на скачивание: это поток для встроенного плеера.
"""
from __future__ import annotations

import html as htmllib
import json
import re
from dataclasses import dataclass, field
from typing import Any


class ParseError(ValueError):
    """Страница получена (200), но метаданные извлечь не удалось (например, изменилась вёрстка)."""


@dataclass
class PageMeta:
    title: str
    video_uuid: str | None = None
    page_url: str | None = None
    duration_s: float | None = None
    poster_url: str | None = None
    qualities: list[int] = field(default_factory=list)
    hls_url: str | None = None
    direct_url: str | None = None
    download_allowed: bool = False
    mime: str | None = None
    size: int | None = None
    protected: bool = False        # в настройках плеера объявлен DRM: поток не скачиваем
    extra: dict[str, Any] = field(default_factory=dict)


def _extract_object(text: str, start: int) -> str | None:
    """Вернуть JSON-объект, начинающийся с `{` в позиции start (учитывает строки и экранирование)."""
    depth, in_str, esc = 0, False, False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def _player_options(text: str) -> dict | None:
    m = re.search(r"var\s+playerOptions\s*=\s*\{", text)
    if not m:
        return None
    raw = _extract_object(text, m.end() - 1)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _script_json(text: str, attr_re: str) -> dict | None:
    m = re.search(rf"<script[^>]*{attr_re}[^>]*>(.*?)</script>", text, re.S | re.I)
    if not m:
        return None
    try:
        v = json.loads(m.group(1).strip().replace("<\\/", "</"))
        return v if isinstance(v, dict) else None
    except json.JSONDecodeError:
        return None


def _title_tag(text: str) -> str | None:
    m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
    return htmllib.unescape(m.group(1)).strip() if m else None


def _iso_duration(s: str | None) -> float | None:
    if not s:
        return None
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", s)
    if not m:
        return None
    h, mi, sec = (float(x) if x else 0.0 for x in m.groups())
    return h * 3600 + mi * 60 + sec


def _declares_drm(obj: Any) -> bool:
    """Есть ли в настройках плеера включённый DRM (ключи drm/widevine/playready/fairplay с непустым значением)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if any(w in str(k).lower() for w in ("drm", "widevine", "playready", "fairplay")) and v not in (None, False, "", {}, []):
                return True
            if _declares_drm(v):
                return True
    elif isinstance(obj, list):
        return any(_declares_drm(x) for x in obj)
    return False


def _d(v) -> dict:
    """Поле страницы может оказаться не объектом (строка, список, null): разбор не должен падать на форме данных."""
    return v if isinstance(v, dict) else {}


def parse_page(text: str) -> PageMeta:
    po = _player_options(text)
    ld = _script_json(text, r'type=["\']application/ld\+json["\']')
    ext = _script_json(text, r'id=["\']mock-download["\']')
    item = None
    if po:
        pl = po.get("playlist")
        if isinstance(pl, list) and pl and isinstance(pl[0], dict):
            item = pl[0]
    if item is None and ld is None:
        raise ParseError("не найдены ни playerOptions, ни JSON-LD")

    title = (item or {}).get("title") or (ld or {}).get("name") or _title_tag(text)
    if not title or not str(title).strip():
        raise ParseError("не удалось определить название материала")
    meta = PageMeta(title=str(title).strip())
    if item:
        meta.video_uuid = item.get("id")
        info = _d(item.get("meta"))
        meta.page_url = info.get("url")
        meta.duration_s = info.get("duration")
        ql = _d(item.get("qualityLabels"))
        meta.qualities = sorted(int(k) for k in ql if str(k).isdigit())
        src = _d(item.get("sources"))
        hls = _d(src.get("hls")).get("src") or _d(src.get("shakahls")).get("src")
        meta.hls_url = hls if isinstance(hls, str) else None
        poster = item.get("poster")                          # у разных материалов это строка-адрес или объект {src: ...}
        poster_src = poster if isinstance(poster, str) else _d(poster).get("src")
        pip = item.get("posterInPreview")
        meta.poster_url = (pip if isinstance(pip, str) and pip else None) or (poster_src if isinstance(poster_src, str) else None)
        meta.extra = {k: info.get(k) for k in ("folderId", "projectId", "workspaceId", "type") if info.get(k)}
    meta.protected = _declares_drm(po) if po else False
    if meta.duration_s is None and ld:
        meta.duration_s = _iso_duration(ld.get("duration"))
    if ext is not None:
        url = ext.get("download_url")
        meta.direct_url = url if isinstance(url, str) and url else None
        meta.download_allowed = bool(ext.get("download_allowed")) and meta.direct_url is not None
        meta.mime = ext.get("mime")
        meta.size = ext.get("size") if isinstance(ext.get("size"), int) else None
    return meta
