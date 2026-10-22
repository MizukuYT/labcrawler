"""Административный CLI координатора.

    python -m lc_coordinator.cli migrate
    python -m lc_coordinator.cli create-user NAME ROLE --password-file FILE
    python -m lc_coordinator.cli rotate-tokens --all --out-dir DIR
    python -m lc_coordinator.cli bootstrap-demo --agents 3 --mock-url http://mock:9000 --out-dir /run/demo

Пароли и токены читаются из файлов/окружения и записываются в файлы (0600); на экран не выводятся.
"""
from __future__ import annotations

import argparse
import os
import secrets as pysecrets
import sys
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import db, models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.security import Role, create_user, hash_password, issue_enrollment_token
from lc_coordinator.services import jobs as jobsvc
from lc_coordinator.services.audit import audit, emit_event


def _write_secret(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def cmd_migrate(a) -> int:
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parent
    cfg = Config()
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db.database_url())
    command.upgrade(cfg, "head")
    print("миграции применены")
    return 0


def _password(a) -> str:
    if a.password_file:
        return Path(a.password_file).read_text(encoding="utf-8").strip()
    if os.environ.get("LC_NEW_PASSWORD"):
        return os.environ["LC_NEW_PASSWORD"]
    raise SystemExit("пароль: --password-file или переменная LC_NEW_PASSWORD")


def cmd_create_user(a) -> int:
    pw = _password(a)
    if len(pw) < 10:
        raise SystemExit("пароль должен быть не короче 10 символов")
    with Session(db.get_engine()) as s:
        if s.scalars(select(m.User).where(m.User.username == a.name)).first():
            raise SystemExit("пользователь уже существует")
        create_user(s, a.name, pw, Role[a.role])
        audit(s, user=None, actor="cli", action="user.create", target_type="user", target_id=a.name,
              details={"role": a.role})
        s.commit()
    print(f"пользователь {a.name} ({a.role}) создан")
    return 0


def cmd_reset_password(a) -> int:
    pw = _password(a)
    with Session(db.get_engine()) as s:
        u = s.scalars(select(m.User).where(m.User.username == a.name)).first()
        if not u:
            raise SystemExit("нет такого пользователя")
        u.password_hash = hash_password(pw)
        audit(s, user=None, actor="cli", action="user.reset_password", target_type="user", target_id=a.name)
        s.commit()
    print("пароль изменён (действующие сессии останутся до истечения срока)")
    return 0


def cmd_rotate_tokens(a) -> int:
    """Отзывает токены агентов и выдаёт новые одноразовые токены регистрации (в файлы)."""
    out = Path(a.out_dir)
    n = 0
    with Session(db.get_engine()) as s:
        q = select(m.Worker)
        if not a.all:
            q = q.where(m.Worker.name == a.worker)
        for w in s.scalars(q):
            w.token_hash = None
            tok = issue_enrollment_token(s, w)
            _write_secret(out / f"{w.name}.token", tok)
            audit(s, user=None, actor="cli", action="worker.rotate_token", target_type="worker", target_id=w.id)
            emit_event(s, op="worker.rotate_token", worker_id=w.id, message=f"токен агента {w.name} отозван (CLI)")
            n += 1
        s.commit()
    print(f"ротировано токенов: {n}; новые токены регистрации записаны в {out}")
    return 0


def cmd_create_job(a) -> int:
    """Создать задание из YAML; диапазон можно переопределить аргументами --from/--to (эквивалент раздела 3)."""
    from lc_common.ranges import RangeError, range_from_cli

    cfg = JobConfig.load_yaml(Path(a.config).read_text(encoding="utf-8"))
    if a.from_ is not None or a.to is not None or a.range:
        try:
            if a.range:
                from lc_common.ranges import parse_range

                cfg.job.range = parse_range(a.range)
            else:
                cfg.job.range = range_from_cli(a.from_, a.to)   # нет --from -> 0, нет --to -> открытая граница
        except RangeError as e:
            raise SystemExit(f"диапазон: {e}")
    with Session(db.get_engine()) as s:
        job, tokens = jobsvc.create_job(s, cfg, user=None, name=a.name)
        if a.start:
            jobsvc.start(s, job.id)
        s.commit()
        r = cfg.job.range
        print(f"задание #{job.id} создано, диапазон [{r.start}, {'∞' if r.end is None else r.end}]{', запущено' if a.start else ''}")
        if tokens and a.tokens_dir:
            for name, tok in tokens.items():
                _write_secret(Path(a.tokens_dir) / f"{name}.token", tok)
            print(f"токены регистрации новых серверов записаны в {a.tokens_dir}")
    return 0


TEAM_ADMINS = ("sasha", "egor", "stefan")      # Саша, Егор, Стефан: три равноправных администратора


def _ensure_team_admins(s: Session, out: Path) -> None:
    """Добавляет недостающих администраторов команды (идемпотентно); пароли дописываются в demo-users.txt."""
    fixed = os.environ.get("LC_DEMO_PASSWORD")
    lines = []
    for name in TEAM_ADMINS:
        if s.scalar(select(m.User.id).where(m.User.username == name)) is None:
            pw = fixed or pysecrets.token_urlsafe(12)
            create_user(s, name, pw, Role.administrator)
            lines.append(f"{name}: {pw}")
    if lines:
        f = out / "demo-users.txt"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass


def cmd_bootstrap_demo(a) -> int:
    """Пользователи трёх ролей + задание с N серверами; токены регистрации и пароли — в файлы.

    Профиль `advanced` добавляет возможности раздела 24: резервный агент и «чистый» SSH-сервер (автомасштабирование),
    адаптивные блоки, дедупликацию, репликацию в S3, автоуправление пропускной способностью."""
    out = Path(a.out_dir)
    threads = [4, 8, 16, 6, 10, 12][: a.agents]
    advanced = a.profile == "advanced"
    with Session(db.get_engine()) as s:
        existing = s.scalar(select(m.User.id).limit(1))
        creds = []
        if existing is None:
            fixed = os.environ.get("LC_DEMO_PASSWORD")          # лабораторный стенд: один известный пароль вместо случайных
            if fixed and len(fixed) < 10:
                raise SystemExit("LC_DEMO_PASSWORD: не короче 10 символов")
            for r in Role:
                pw = fixed or pysecrets.token_urlsafe(12)
                create_user(s, r.name, pw, r)
                creds.append(f"{r.name}: {pw}")
            _write_secret(out / "demo-users.txt", "\n".join(creds) + "\n")
        _ensure_team_admins(s, out)
        if a.agents == 0:            # стенд только с настоящими серверами: пользователи есть, задания и контейнерных серверов нет
            print(f"пользователи созданы, пароли записаны в {out}; задание не создаётся (--agents 0)")
            s.commit()
            return 0
        if s.scalar(select(m.Job.id).where(m.Job.name == "demo").limit(1)) is not None:
            # повторный запуск стенда (стенд поднимают каждый день): пробное задание уже есть, второе не создаём
            print("пробное задание demo уже существует — пропуск")
            s.commit()
            return 0
        servers = "".join(
            f"  - {{name: agent-{i + 1}, host: agent-{i + 1}, ssh_port: 22, ssh_user: downloader, "
            f"ssh_key: /run/secrets/worker-key, threads: {t}, min_free_space_gb: 1, storage_path: /data/videos}}\n"
            for i, t in enumerate(threads))
        extra_job = ""
        if advanced:
            servers += ("  - {name: agent-4, host: agent-4, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key,"
                        " threads: 6, min_free_space_gb: 1, storage_path: /data/videos, standby: true}\n"
                        "  - {name: sshhost, host: sshhost, ssh_port: 22, ssh_user: downloader, ssh_key: /run/secrets/worker-key,"
                        " threads: 8, min_free_space_gb: 1, storage_path: /data/videos, standby: true}\n")
            extra_job = ("  adaptive_chunks: {enabled: true, target_seconds: 20}\n  dedup: {mode: link}\n"
                         "  replication: {enabled: true, kind: s3, endpoint_url: 'http://s3:9090', bucket: lc-archive, prefix: demo,"
                         " access_key_ref: /run/secrets/s3_access, secret_key_ref: /run/secrets/s3_secret}\n"
                         "  bandwidth: {limit_mbps: 800, auto: true, min_mbps: 40}\n"
                         "  autoscale: {enabled: true, min_servers: 1, scale_up_eta_s: 45, scale_down_eta_s: 8, cooldown_s: 15}\n")
        rng = f"{{from: 0, to: {a.ids}}}"
        yaml = (f"job:\n  range: {rng}\n  chunk_size: {a.chunk}\n  lease_seconds: 30\n  global_rate_limit_rps: 200\n"
                f"  url_template: \"{a.mock_url}/{{id}}\"\n  allowed_hosts: [{a.mock_host}]\n  download_policy: open_streams\n"
                f"  request_timeout_seconds: 20\n{extra_job}servers:\n{servers}")
        job, tokens = jobsvc.create_job(s, JobConfig.load_yaml(yaml), user=None, name="demo")
        for name, tok in tokens.items():
            _write_secret(out / "enroll" / f"{name}.token", tok)
        s.commit()
        print(f"создано задание #{job.id}; токены регистрации и пароли записаны в {out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lc-admin")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate").set_defaults(fn=cmd_migrate)
    c = sub.add_parser("create-user")
    c.add_argument("name")
    c.add_argument("role", choices=[r.name for r in Role])
    c.add_argument("--password-file")
    c.set_defaults(fn=cmd_create_user)
    r = sub.add_parser("reset-password")
    r.add_argument("name")
    r.add_argument("--password-file")
    r.set_defaults(fn=cmd_reset_password)
    t = sub.add_parser("rotate-tokens")
    g = t.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--worker")
    t.add_argument("--out-dir", required=True)
    t.set_defaults(fn=cmd_rotate_tokens)
    j = sub.add_parser("create-job", help="создать задание из YAML (--from/--to переопределяют диапазон)")
    j.add_argument("config")
    j.add_argument("--name", default="")
    j.add_argument("--range", help='"[A,B]", "A", "[A,]" или пусто')
    j.add_argument("--from", dest="from_", type=int)
    j.add_argument("--to", type=int)
    j.add_argument("--start", action="store_true")
    j.add_argument("--tokens-dir")
    j.set_defaults(fn=cmd_create_job)
    b = sub.add_parser("bootstrap-demo")
    b.add_argument("--agents", type=int, default=3)
    b.add_argument("--ids", type=int, default=5000)
    b.add_argument("--chunk", type=int, default=250)
    b.add_argument("--profile", choices=("basic", "advanced"), default=os.environ.get("LC_DEMO_PROFILE", "basic"))
    b.add_argument("--mock-url", default="http://mock:9000")
    b.add_argument("--mock-host", default="mock")
    b.add_argument("--out-dir", required=True)
    b.set_defaults(fn=cmd_bootstrap_demo)
    a = p.parse_args(argv)
    db.init_db()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
