"""Пакет агента: исходный код `lc_agent` + `lc_common` одним архивом (раздел 24: автоматическое обновление агентов).

Тот же архив используется при установке агента по SSH и при самообновлении агента. Идентификатор сборки
(`build_id`) — SHA-256 по содержимому всех .py-файлов обоих пакетов, поэтому он одинаков у координатора и агента,
у которых один и тот же код, независимо от способа установки.
"""
from __future__ import annotations

import hashlib
import io
import tarfile
from pathlib import Path, PurePosixPath

PACKAGES = ("lc_agent", "lc_common")
# зависимости агента (без координатора, БД и веб-фреймворка); boto3 нужен только для репликации в S3
AGENT_REQUIREMENTS = ("httpx>=0.27", "psutil>=6.0", "pydantic>=2.8")
OPTIONAL_REQUIREMENTS = {"replication": ("boto3>=1.34",)}
MAX_BUNDLE_BYTES = 8 * 1024 * 1024


class BundleError(Exception):
    pass


def build_id_of(items: list[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for name, data in sorted(items):
        h.update(name.encode())
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()[:16]


def collect(source_dirs: dict[str, Path] | None = None) -> list[tuple[str, bytes]]:
    """[(относительный путь, содержимое)] для всех .py пакетов агента."""
    if source_dirs is None:
        import lc_agent
        import lc_common

        source_dirs = {"lc_agent": Path(lc_agent.__file__).resolve().parent,
                       "lc_common": Path(lc_common.__file__).resolve().parent}
    items: list[tuple[str, bytes]] = []
    for pkg in PACKAGES:
        base = source_dirs[pkg]
        for p in sorted(base.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            items.append((f"{pkg}/{PurePosixPath(p.relative_to(base)).as_posix()}", p.read_bytes()))
    return items


def local_build_id(source_dirs: dict[str, Path] | None = None) -> str:
    return build_id_of(collect(source_dirs))


def build_bundle(source_dirs: dict[str, Path] | None = None) -> tuple[bytes, str]:
    """Детерминированный tar.gz (без времени/владельцев) и build_id."""
    items = collect(source_dirs)
    raw = io.BytesIO()
    import gzip

    with gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            for name, data in sorted(items):
                ti = tarfile.TarInfo(name)
                ti.size, ti.mtime, ti.mode, ti.uid, ti.gid, ti.uname, ti.gname = len(data), 0, 0o644, 0, 0, "", ""
                tf.addfile(ti, io.BytesIO(data))
    data = raw.getvalue()
    if len(data) > MAX_BUNDLE_BYTES:
        raise BundleError("пакет агента слишком велик")
    return data, build_id_of(items)


def extract_bundle(data: bytes, dest: Path) -> str:
    """Безопасная распаковка: только файлы .py внутри lc_agent/ и lc_common/, без ссылок и выхода за каталог."""
    if len(data) > MAX_BUNDLE_BYTES:
        raise BundleError("архив слишком велик")
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    items: list[tuple[str, bytes]] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for ti in tf.getmembers():
                p = PurePosixPath(ti.name)
                if (not ti.isfile() or p.is_absolute() or ".." in p.parts or p.parts[0] not in PACKAGES
                        or p.suffix != ".py"):
                    raise BundleError(f"недопустимый элемент архива: {ti.name!r}")
                f = tf.extractfile(ti)
                items.append((ti.name, f.read() if f else b""))
    except (tarfile.TarError, OSError, EOFError) as e:
        raise BundleError(f"архив повреждён: {type(e).__name__}") from None
    for name, content in items:
        target = (root / name).resolve()
        if root not in target.parents:
            raise BundleError(f"путь вне каталога: {name!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return build_id_of(items)
