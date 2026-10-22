"""Профили bootstrap-demo: базовый (три агента) и advanced (раздел 24: резерв, SSH-сервер, S3, автомасштабирование)."""
from argparse import Namespace

import pytest
from sqlalchemy.orm import Session

from lc_coordinator import cli, db, models as m
from lc_coordinator.config import JobConfig

BASE_USERS = {"viewer", "operator", "administrator"}
TEAM = {"sasha", "egor", "stefan"}


def run(pg_url, tmp_path, profile):
    db.init_db(pg_url)
    args = Namespace(agents=3, ids=5000, chunk=250, mock_url="http://mock:9000", mock_host="mock", out_dir=str(tmp_path),
                     profile=profile)
    assert cli.cmd_bootstrap_demo(args) == 0


def test_basic_profile_creates_three_servers_and_users(engine, pg_url, tmp_path):
    run(pg_url, tmp_path, "basic")
    with Session(engine) as s:
        job = s.query(m.Job).one()
        cfg = JobConfig.model_validate(job.config)
        assert [x.name for x in cfg.servers] == ["agent-1", "agent-2", "agent-3"] and not any(x.standby for x in cfg.servers)
        assert cfg.job.replication.enabled is False and cfg.job.autoscale.enabled is False
        assert {u.username for u in s.query(m.User)} == BASE_USERS | TEAM
    assert sorted(p.name for p in (tmp_path / "enroll").iterdir()) == ["agent-1.token", "agent-2.token", "agent-3.token"]
    users = (tmp_path / "demo-users.txt").read_text(encoding="utf-8")
    assert users.count(":") == 6


def test_advanced_profile_enables_every_extension(engine, pg_url, tmp_path):
    run(pg_url, tmp_path, "advanced")
    with Session(engine) as s:
        job = s.query(m.Job).one()
        cfg = JobConfig.model_validate(job.config)
        jc = cfg.job
        assert jc.adaptive_chunks.enabled and jc.dedup.mode == "link" and jc.autoscale.enabled
        assert jc.replication.enabled and jc.replication.kind == "s3" and jc.replication.bucket == "lc-archive"
        assert jc.replication.access_key_ref == "/run/secrets/s3_access"                   # ключи — только ссылками
        assert jc.bandwidth.limit_mbps == 800 and jc.bandwidth.auto
        standby = {x.name for x in cfg.servers if x.standby}
        assert standby == {"agent-4", "sshhost"} and len(cfg.servers) == 5
        links = {w.name: (l.standby, l.enabled) for l, w in s.query(m.JobWorker, m.Worker).join(m.Worker)}
        assert links["agent-4"] == (True, False) and links["sshhost"] == (True, False) and links["agent-1"] == (False, True)
    assert (tmp_path / "enroll" / "agent-4.token").exists() and (tmp_path / "enroll" / "sshhost.token").exists()


def test_profile_is_taken_from_environment_by_the_real_entry_point(engine, pg_url, tmp_path, monkeypatch):
    monkeypatch.setenv("LC_DEMO_PROFILE", "advanced")
    monkeypatch.setenv("TEST_DATABASE_URL", pg_url)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL_FILE", raising=False)
    assert cli.main(["bootstrap-demo", "--agents", "3", "--ids", "100", "--out-dir", str(tmp_path)]) == 0
    with Session(engine) as s:
        names = {w.name for w in s.query(m.Worker)}
    assert names == {"agent-1", "agent-2", "agent-3", "agent-4", "sshhost"}


def test_zero_agents_profile_creates_only_users_for_real_servers(engine, pg_url, tmp_path):
    """compose.vm.yml: реестр без контейнерных серверов и без пробного задания — в интерфейсе только настоящие серверы."""
    db.init_db(pg_url)
    args = Namespace(agents=0, ids=5000, chunk=250, mock_url="http://mock:9000", mock_host="mock", out_dir=str(tmp_path),
                     profile="basic")
    assert cli.cmd_bootstrap_demo(args) == 0
    with Session(engine) as s:
        assert s.query(m.Job).count() == 0 and s.query(m.Worker).count() == 0
        assert {u.username for u in s.query(m.User)} == BASE_USERS | TEAM
    assert (tmp_path / "demo-users.txt").read_text(encoding="utf-8").count(":") == 6


def test_restarting_the_stand_does_not_duplicate_the_demo_job(engine, pg_url, tmp_path):
    """start.bat запускает bootstrap при каждом включении стенда: пробное задание создаётся один раз."""
    run(pg_url, tmp_path, "basic")
    run(pg_url, tmp_path, "basic")
    with Session(engine) as s:
        assert s.query(m.Job).filter_by(name="demo").count() == 1 and s.query(m.Worker).count() == 3


def test_three_team_admins_have_equal_administrator_rights(engine, pg_url, tmp_path, monkeypatch):
    """Саша, Егор и Стефан — администраторы с одинаковыми правами; повторный запуск стенда ничего не дублирует."""
    from lc_coordinator.security import Role, user_role

    monkeypatch.setenv("LC_DEMO_PASSWORD", "CommonPass2026")
    run(pg_url, tmp_path, "basic")
    run(pg_url, tmp_path, "basic")
    with Session(engine) as s:
        users = {u.username: u for u in s.query(m.User)}
        assert TEAM <= set(users) and s.query(m.User).count() == 6
        assert {user_role(s, users[n].id) for n in TEAM} == {Role.administrator}
        assert user_role(s, users["administrator"].id) == Role.administrator
    text = (tmp_path / "demo-users.txt").read_text(encoding="utf-8")
    assert all(f"{n}: CommonPass2026" in text for n in TEAM) and text.count("sasha:") == 1


def test_team_admins_are_added_to_an_existing_stand(engine, pg_url, tmp_path):
    """Стенд, созданный до появления команды, получает администраторов при следующем запуске."""
    from lc_coordinator.security import Role, create_user

    db.init_db(pg_url)
    with Session(engine) as s:
        create_user(s, "administrator", "x" * 12, Role.administrator)
        s.commit()
    run(pg_url, tmp_path, "basic")
    with Session(engine) as s:
        assert {u.username for u in s.query(m.User)} >= TEAM | {"administrator"}
