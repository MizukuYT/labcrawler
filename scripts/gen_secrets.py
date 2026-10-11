"""Генерация секретов для стенда (кроссплатформенно): secrets/*. Каталог в .gitignore; значения не печатаются.

    python scripts/gen_secrets.py [--agents 3] [--force]

Создаёт недостающее (повторный запуск безопасен и ничего не перезаписывает без --force):
db_password, database_url, session_secret, signing_key (мастер-секрет подписи сообщений агентов), worker-key (+ .pub),
authorized_keys, ssh_host_ed25519_key (+ .pub), known_hosts (agent-1..N, резервные агенты и sshhost),
s3_access/s3_secret (ключи тестового объектного хранилища). Caddy-ключей нет (tls internal).
"""
from __future__ import annotations

import argparse
import os
import secrets as pysecrets
from pathlib import Path

import asyncssh

ROOT = Path(__file__).resolve().parent.parent


def write(path: Path, text: str | bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def ensure_secrets(agents: int = 3, force: bool = False, base: Path | None = None) -> list[str]:
    """Создаёт отсутствующие секреты; возвращает имена созданных файлов."""
    d = base or ROOT / "secrets"
    made: list[str] = []

    def need(name: str) -> bool:
        p = d / name
        if p.is_dir():                  # Docker создаёт каталог на месте отсутствующего файла секрета — это ошибка
            import shutil

            shutil.rmtree(p)
        if force or not p.exists():
            made.append(name)
            return True
        return False

    if need("db_password"):
        pw = pysecrets.token_urlsafe(24)
        write(d / "db_password", pw)
        write(d / "database_url", f"postgresql+psycopg://lc:{pw}@postgres:5432/lc")
        made.append("database_url")
    elif not (d / "database_url").exists():
        raise SystemExit("есть db_password, но нет database_url: запустите с --force")
    for name in ("session_secret", "signing_key"):
        if need(name):
            write(d / name, pysecrets.token_urlsafe(48))
    if need("s3_access"):
        write(d / "s3_access", "lc" + pysecrets.token_hex(6))
    if need("s3_secret"):
        write(d / "s3_secret", pysecrets.token_urlsafe(24))
    if need("worker-key"):
        ck = asyncssh.generate_private_key("ssh-ed25519", comment="lc-coordinator")
        write(d / "worker-key", ck.export_private_key())
        write(d / "worker-key.pub", ck.export_public_key(), 0o644)
        write(d / "authorized_keys", ck.export_public_key(), 0o644)
        made.append("authorized_keys")
    if need("ssh_host_ed25519_key"):
        hk = asyncssh.generate_private_key("ssh-ed25519", comment="lc-agent-host")
        write(d / "ssh_host_ed25519_key", hk.export_private_key())
        write(d / "ssh_host_ed25519_key.pub", hk.export_public_key(), 0o644)
    # known_hosts зависит от открытого ключа хоста и списка имён: пересоздаётся, если чего-то не хватает
    pub_path = d / "ssh_host_ed25519_key.pub"
    if not pub_path.exists():           # открытый ключ хоста выводится из закрытого (старые стенды его не сохраняли)
        write(pub_path, asyncssh.import_private_key((d / "ssh_host_ed25519_key").read_bytes()).export_public_key(), 0o644)
    key_type, key_b64 = pub_path.read_text(encoding="utf-8").strip().split()[:2]
    names = [f"agent-{i}" for i in range(1, agents + 3)] + ["sshhost"]       # + резервные агенты и «чистый» SSH-сервер
    kh = d / "known_hosts"
    if force or not kh.exists() or any(f"{n} " not in kh.read_text(encoding="utf-8") for n in names):
        write(kh, "".join(f"{n} {key_type} {key_b64}\n" for n in names), 0o644)
        made.append("known_hosts")
    return made


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", type=int, default=3)
    ap.add_argument("--force", action="store_true", help="пересоздать все секреты (старые ключи и пароли будут заменены)")
    a = ap.parse_args()
    made = ensure_secrets(a.agents, a.force)
    print("секреты созданы: " + ", ".join(made) if made else "секреты уже на месте (значения не выводятся)")


if __name__ == "__main__":
    main()
