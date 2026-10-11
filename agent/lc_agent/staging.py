"""Запуск подготовленной версии агента после самообновления (раздел 24). Только стандартная библиотека.

Обновление раскладывается в `<state>/updates/<build>/` (каталоги lc_agent и lc_common). Указатель `pointer.json` говорит,
какую сборку запускать. При старте `maybe_reexec` перезапускает процесс с этим каталогом в начале PYTHONPATH. Новая
сборка подтверждает работоспособность (`mark_boot_ok`) после первого успешного heartbeat; если за `MAX_ATTEMPTS` запусков
подтверждения не было (код падает при старте), указатель отключается — агент откатывается на установленную версию.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Callable

MAX_ATTEMPTS = 3
KEEP = 2
ENV_STAGED = "LC_AGENT_STAGED"


def updates_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "updates"


def stage_dir(state_dir: Path, build: str) -> Path:
    return updates_dir(state_dir) / build


def _pointer(state_dir: Path) -> Path:
    return updates_dir(state_dir) / "pointer.json"


def read_pointer(state_dir: Path) -> dict | None:
    try:
        return json.loads(_pointer(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_pointer(state_dir: Path, data: dict) -> None:
    p = _pointer(state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, p)


def activate(state_dir: Path, build: str, prev: str | None) -> None:
    ptr = read_pointer(state_dir) or {}
    write_pointer(state_dir, {"build": build, "attempts": 0, "confirmed": False, "disabled": False, "prev": prev,
                              "failed": ptr.get("failed", [])})
    prune(state_dir, keep={build, prev or ""})


def prune(state_dir: Path, keep: set[str]) -> None:
    d = updates_dir(state_dir)
    if not d.is_dir():
        return
    dirs = sorted((p for p in d.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in dirs[KEEP:]:
        if p.name not in keep:
            shutil.rmtree(p, ignore_errors=True)


def failed_builds(state_dir: Path) -> set[str]:
    return set((read_pointer(state_dir) or {}).get("failed", []))


def maybe_reexec(argv: list[str], state_dir: Path, execve: Callable = os.execve) -> bool:
    """Перезапустить процесс из подготовленной сборки, если она назначена. True — перезапуск выполнен (в проде не вернётся)."""
    ptr = read_pointer(state_dir)
    if not ptr or ptr.get("disabled") or not ptr.get("build"):
        return False
    build = ptr["build"]
    if os.environ.get(ENV_STAGED) == build:
        return False                                    # уже работаем из этой сборки
    d = stage_dir(state_dir, build)
    if not d.is_dir():
        ptr["disabled"] = True
        write_pointer(state_dir, ptr)
        return False
    if not ptr.get("confirmed") and ptr.get("attempts", 0) >= MAX_ATTEMPTS:
        ptr["disabled"], ptr["failed"] = True, sorted(set(ptr.get("failed", [])) | {build})
        write_pointer(state_dir, ptr)                   # откат: сборка не смогла подтвердить работоспособность
        return False
    if not ptr.get("confirmed"):
        ptr["attempts"] = ptr.get("attempts", 0) + 1
        write_pointer(state_dir, ptr)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(d) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env[ENV_STAGED] = build
    execve(sys.executable, [sys.executable, "-m", "lc_agent", *argv], env)
    return True


def mark_boot_ok(state_dir: Path) -> bool:
    """Подтвердить, что подготовленная сборка запустилась и общается с координатором."""
    ptr = read_pointer(state_dir)
    if ptr and os.environ.get(ENV_STAGED) == ptr.get("build") and not ptr.get("confirmed"):
        ptr["confirmed"], ptr["attempts"] = True, 0
        write_pointer(state_dir, ptr)
        return True
    return False


def mark_failed(state_dir: Path, build: str) -> None:
    ptr = read_pointer(state_dir) or {}
    ptr["failed"] = sorted(set(ptr.get("failed", [])) | {build})
    write_pointer(state_dir, ptr)
