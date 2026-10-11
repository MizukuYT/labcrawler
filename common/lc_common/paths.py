"""Безопасные пути и нормализация имён (разделы 8, 14).

Основное имя каталога — идентификатор. Название материала хранится только в metadata.json
и никогда не используется как имя файла/каталога.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path


class PathEscape(ValueError):
    """Путь выходит за пределы настроенного каталога хранения."""


_ALLOWED_EXT = ("mp4", "webm", "mkv", "mov", "ts")
_MIME_EXT = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
    "video/quicktime": "mov",
    "video/mp2t": "ts",
}


def id_prefix(i: int) -> str:
    return str(i)[:3]


def resolve_inside(root: Path, *parts: str) -> Path:
    """Склеивает путь и гарантирует, что результат (с учётом симлинков) внутри root."""
    root_r = Path(root).resolve()
    target = root_r.joinpath(*parts).resolve()
    try:
        target.relative_to(root_r)
    except ValueError:
        raise PathEscape(f"путь выходит за пределы каталога хранения: {target}") from None
    return target


def item_dir(storage_root: Path, i: int) -> Path:
    """{storage_path}/{id-prefix}/{id}/"""
    if i < 0:
        raise PathEscape("отрицательный идентификатор")
    return resolve_inside(storage_root, id_prefix(i), str(i))


def sanitize_title(title: str, max_len: int = 200) -> str:
    """Название для отображения/метаданных: без управляющих и bidi-символов, ограниченной длины."""
    cleaned = []
    for ch in title:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Cn") or ch in "  ":
            cleaned.append(" ")
        else:
            cleaned.append(ch)
    s = re.sub(r"\s+", " ", "".join(cleaned)).strip()
    return s[:max_len]


def safe_extension(mime_or_name: str | None) -> str:
    """Расширение файла из белого списка; иначе 'bin'."""
    if not mime_or_name:
        return "bin"
    v = mime_or_name.strip().lower().split(";")[0].strip()
    if v in _MIME_EXT:
        return _MIME_EXT[v]
    m = re.fullmatch(r".*\.([a-z0-9]{1,5})", v)
    if m and m.group(1) in _ALLOWED_EXT and "/" not in v.rsplit(".", 1)[0][-1:]:
        return m.group(1)
    return "bin"


def is_inside_pure(root: str, path: str) -> bool:
    """Проверка без файловой системы (координатор не видит диск агента): path лежит внутри root,
    без компонентов '..', NUL и переходов между дисками. Поддерживает POSIX и Windows-пути."""
    if not root or not path or "\x00" in path or "\x00" in root:
        return False
    win = ("\\" in root) or (len(root) > 1 and root[1] == ":")
    mod = __import__("ntpath" if win else "posixpath")
    if win:
        root_n, path_n = root.replace("/", "\\"), path.replace("/", "\\")
    else:
        root_n, path_n = root, path
    if any(part == ".." for part in re.split("[\\\\/]", path_n)):
        return False
    r = mod.normpath(root_n)
    p = mod.normpath(path_n)
    if win:
        r, p = r.lower(), p.lower()
    sep = "\\" if win else "/"
    return p == r or p.startswith(r.rstrip(sep) + sep)
