"""Генерация секретов стенда: идемпотентность, дозаполнение недостающего, защита от каталогов-«заглушек» Docker."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from gen_secrets import ensure_secrets  # noqa: E402

ALL = {"db_password", "database_url", "session_secret", "signing_key", "s3_access", "s3_secret", "worker-key",
       "worker-key.pub", "authorized_keys", "ssh_host_ed25519_key", "ssh_host_ed25519_key.pub", "known_hosts"}


def test_creates_everything_once_and_is_idempotent(tmp_path):
    made = ensure_secrets(3, base=tmp_path)
    assert ALL <= {p.name for p in tmp_path.iterdir()} and "signing_key" in made
    before = {n: (tmp_path / n).read_bytes() for n in ALL}
    assert ensure_secrets(3, base=tmp_path) == []                               # повторный запуск ничего не меняет
    assert {n: (tmp_path / n).read_bytes() for n in ALL} == before


def test_known_hosts_covers_agents_standby_and_sshhost(tmp_path):
    ensure_secrets(3, base=tmp_path)
    names = {line.split()[0] for line in (tmp_path / "known_hosts").read_text(encoding="utf-8").splitlines()}
    assert names == {"agent-1", "agent-2", "agent-3", "agent-4", "agent-5", "sshhost"}


def test_adds_only_what_is_missing_keeping_existing_keys(tmp_path):
    ensure_secrets(3, base=tmp_path)
    db_before = (tmp_path / "db_password").read_text(encoding="utf-8")
    (tmp_path / "signing_key").unlink()                                          # секрет появился в новой версии проекта
    (tmp_path / "s3_secret").unlink()
    made = ensure_secrets(3, base=tmp_path)
    assert set(made) == {"signing_key", "s3_secret"} and (tmp_path / "db_password").read_text(encoding="utf-8") == db_before


def test_directory_placeholder_left_by_docker_is_replaced(tmp_path):
    ensure_secrets(3, base=tmp_path)
    (tmp_path / "signing_key").unlink()
    (tmp_path / "signing_key").mkdir()                                           # так Docker «создаёт» отсутствующий секрет
    assert "signing_key" in ensure_secrets(3, base=tmp_path) and (tmp_path / "signing_key").is_file()


def test_known_hosts_is_extended_when_more_agents_requested(tmp_path):
    ensure_secrets(3, base=tmp_path)
    ensure_secrets(6, base=tmp_path)
    assert "agent-8" in (tmp_path / "known_hosts").read_text(encoding="utf-8")


def test_secret_values_are_not_printed(tmp_path, capsys):
    import gen_secrets

    gen_secrets.ensure_secrets(3, base=tmp_path)
    out = capsys.readouterr().out
    assert out == ""
    for p in tmp_path.iterdir():
        v = p.read_text(encoding="utf-8").strip()
        if len(v) > 20 and "BEGIN" not in v and " " not in v:
            assert v not in out
