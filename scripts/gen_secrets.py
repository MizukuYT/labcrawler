"""Генерация секретов для стенда (кроссплатформенно): secrets/*. Каталог в .gitignore; значения не печатаются.

    python scripts/gen_secrets.py [--agents 3]

Создаёт: db_password, database_url, session_secret, worker-key (+ .pub), authorized_keys,
ssh_host_ed25519_key (+ .pub), known_hosts (записи agent-1..N), Caddy-ключей нет (tls internal).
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agents", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    d = ROOT / "secrets"
    if (d / "db_password").exists() and not a.force:
        print("secrets/ уже существует (--force для пересоздания)")
        return
    pw = pysecrets.token_urlsafe(24)
    write(d / "db_password", pw)
    write(d / "database_url", f"postgresql+psycopg://lc:{pw}@postgres:5432/lc")
    write(d / "session_secret", pysecrets.token_urlsafe(48))
    ck = asyncssh.generate_private_key("ssh-ed25519", comment="lc-coordinator")
    write(d / "worker-key", ck.export_private_key())
    write(d / "worker-key.pub", ck.export_public_key(), 0o644)
    write(d / "authorized_keys", ck.export_public_key(), 0o644)
    hk = asyncssh.generate_private_key("ssh-ed25519", comment="lc-agent-host")
    write(d / "ssh_host_ed25519_key", hk.export_private_key())
    pub = hk.export_public_key().decode().strip()
    key_type, key_b64 = pub.split()[:2]
    write(d / "known_hosts", "".join(f"agent-{i} {key_type} {key_b64}\n" for i in range(1, a.agents + 1)), 0o644)
    print(f"секреты созданы в {d} (значения не выводятся)")


if __name__ == "__main__":
    main()
