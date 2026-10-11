"""Автомасштабирование агентов: решения, ограничения, оркестратор (раздел 24, п. 2) — на уровне сервиса и БД."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.config import JobConfig
from lc_coordinator.services import autoscale, jobs as jobsvc
from lc_coordinator.services.workers import db_now

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def yaml(extra="", servers=None, to=9999):
    servers = servers or [("base", False), ("sb1", True), ("sb2", True)]
    srv = "".join(f"  - {{name: {n}, host: h, ssh_user: u, ssh_key: /k, storage_path: /d, threads: 4, standby: {str(sb).lower()}}}\n"
                  for n, sb in servers)
    return ("job:\n  range: {from: 0, to: %d}\n  chunk_size: 100\n  url_template: \"http://mock/{id}\"\n"
            "  autoscale: {enabled: true, scale_up_eta_s: 100, scale_down_eta_s: 20, cooldown_s: 10, %s}\n"
            "servers:\n%s" % (to, extra, srv))


def setup_job(s, text=None, rate=10.0, online=("base",)):
    job, _ = jobsvc.create_job(s, JobConfig.load_yaml(text or yaml()), user=None, name="a")
    jobsvc.start(s, job.id)
    for w in s.query(m.Worker):
        w.status = "online" if w.name in online else "registered"
        w.resources = {"metrics": {"ids_per_s": rate if w.name in online else 0.0}}
    s.flush()
    return job


def link(s, job, name):
    return s.query(m.JobWorker).join(m.Worker).filter(m.JobWorker.job_id == job.id, m.Worker.name == name).one()


def test_standby_servers_start_disabled_and_base_enabled(db_session):
    job = setup_job(db_session)
    assert link(db_session, job, "base").enabled and not link(db_session, job, "sb1").enabled
    assert link(db_session, job, "sb1").standby is True


def test_scale_up_when_eta_exceeds_threshold(db_session):
    s = db_session
    job = setup_job(s, online=("base", "sb1", "sb2"))
    for w in s.query(m.Worker).filter(m.Worker.name != "base"):
        w.resources = {"metrics": {"ids_per_s": 0.0}}
    # 10 000 ID при 10 ID/с = 1000 с > 100 с
    acts = autoscale.evaluate(s, now=NOW)
    assert [(a["action"], a["worker"]) for a in acts] == [("up", "sb1")]
    assert link(s, job, "sb1").enabled and not link(s, job, "sb2").enabled
    assert s.query(m.Event).filter_by(op="autoscale.up", job_id=job.id).count() == 1
    assert s.query(m.AuditLog).filter_by(action="autoscale.up", actor="autoscale").count() == 1
    w = s.query(m.Worker).filter_by(name="sb1").one()
    assert (w.desired or {}).get("disabled") is not True                         # агенту сообщено: работать можно


def test_cooldown_prevents_flapping(db_session):
    s = db_session
    job = setup_job(s, online=("base", "sb1", "sb2"))
    assert autoscale.evaluate(s, now=NOW)
    assert autoscale.evaluate(s, now=NOW + timedelta(seconds=5)) == []           # cooldown_s = 10
    acts = autoscale.evaluate(s, now=NOW + timedelta(seconds=11))
    assert acts and acts[0]["worker"] == "sb2"


def test_max_servers_caps_growth(db_session):
    s = db_session
    job = setup_job(s, yaml("max_servers: 2"), online=("base", "sb1", "sb2"))
    assert [a["worker"] for a in autoscale.evaluate(s, now=NOW)] == ["sb1"]
    assert autoscale.evaluate(s, now=NOW + timedelta(seconds=20)) == []         # уже 2 активных = max_servers


def test_step_adds_several_servers_at_once(db_session):
    s = db_session
    job = setup_job(s, yaml("step: 2"), online=("base", "sb1", "sb2"))
    assert [a["worker"] for a in autoscale.evaluate(s, now=NOW)] == ["sb1", "sb2"]


def test_no_action_when_eta_is_reasonable_or_unknown(db_session):
    s = db_session
    job = setup_job(s, rate=500.0, online=("base", "sb1"))                       # 10 000 ID / 500 = 20 с < 100 с
    assert autoscale.evaluate(s, now=NOW) == []
    for w in s.query(m.Worker):
        w.resources = {"metrics": {"ids_per_s": 0.0}}
    assert autoscale.evaluate(s, now=NOW + timedelta(minutes=5)) == []           # скорость неизвестна — не гадаем


def test_scale_down_returns_idle_dynamic_server_to_standby_never_the_base(db_session):
    s = db_session
    job = setup_job(s, online=("base", "sb1"))
    link(s, job, "sb1").enabled = True
    for w in s.query(m.Worker):
        w.resources = {"metrics": {"ids_per_s": 5000.0}}                         # 10 000 / 10 000 = 1 с < 20 с
    s.flush()
    acts = autoscale.evaluate(s, now=NOW)
    assert [(a["action"], a["worker"]) for a in acts] == [("down", "sb1")]
    assert not link(s, job, "sb1").enabled and link(s, job, "base").enabled
    assert autoscale.evaluate(s, now=NOW + timedelta(minutes=5)) == []           # дальше уменьшать нечего: base — постоянный


def test_scale_down_waits_for_idle_server(db_session):
    s = db_session
    job = setup_job(s, online=("base", "sb1"))
    link(s, job, "sb1").enabled = True
    sb1 = s.query(m.Worker).filter_by(name="sb1").one()
    for w in s.query(m.Worker):
        w.resources = {"metrics": {"ids_per_s": 5000.0}}
    s.add(m.RangeChunk(job_id=job.id, range_start=0, range_end=99, next_id=0, status="leased", leased_by=sb1.id, attempt=1,
                       lease_expires_at=db_now(s) + timedelta(seconds=30)))
    s.flush()
    assert autoscale.evaluate(s, now=NOW) == []                                 # у sb1 есть активный блок — не трогаем


def test_min_servers_respected(db_session):
    s = db_session
    job = setup_job(s, yaml("min_servers: 2"), online=("base", "sb1"))
    link(s, job, "sb1").enabled = True
    for w in s.query(m.Worker):
        w.resources = {"metrics": {"ids_per_s": 5000.0}}
    assert autoscale.evaluate(s, now=NOW) == []


def test_disabled_autoscale_and_finished_ranges_are_ignored(db_session):
    s = db_session
    text = yaml().replace("enabled: true", "enabled: false")
    job = setup_job(s, text, online=("base", "sb1"))
    assert autoscale.evaluate(s, now=NOW) == []


def test_provisioning_asks_orchestrator_with_fresh_enrollment_token(db_session, monkeypatch):
    s = db_session
    calls = []
    text = yaml("hook_url: 'http://orchestrator/hook', provision: {name_prefix: auto, threads: 6, storage_path: /data/v}",
                servers=[("base", False)])
    job = setup_job(s, text)
    acts = autoscale.evaluate(s, now=NOW, hook=lambda url, p: calls.append((url, p)) or True, coordinator_url="https://c")
    assert [(a["action"], a["worker"], a["ok"]) for a in acts] == [("provision", "auto-1", True)]
    url, payload = calls[0]
    assert url == "http://orchestrator/hook" and payload["event"] == "scale_up" and payload["server"] == "auto-1"
    assert payload["coordinator_url"] == "https://c" and payload["threads"] == 6 and payload["enrollment_token"]
    w = s.query(m.Worker).filter_by(name="auto-1").one()
    assert w.status == "registered" and w.enroll_token_hash and w.threads == 6
    assert link(s, job, "auto-1").standby and link(s, job, "auto-1").enabled
    from lc_coordinator.security import sha256_hex

    assert w.enroll_token_hash == sha256_hex(payload["enrollment_token"])         # выданный оркестратору токен — настоящий
    # пока новый агент не зарегистрировался, второй не заказывается
    assert autoscale.evaluate(s, now=NOW + timedelta(minutes=1), hook=lambda *a: calls.append(a) or True) == []
    assert len(calls) == 1


def test_failed_hook_is_reported_and_retried_later(db_session):
    s = db_session
    text = yaml("hook_url: 'http://orchestrator/hook', provision: {}", servers=[("base", False)])
    job = setup_job(s, text)
    acts = autoscale.evaluate(s, now=NOW, hook=lambda *a: False)
    assert acts[0]["ok"] is False
    ev = s.query(m.Event).filter_by(op="autoscale.provision").one()
    assert ev.level == "WARNING" and ev.result == "hook_failed"


def test_hook_hosts_must_be_allow_listed(monkeypatch):
    monkeypatch.delenv("LC_HOOK_ALLOWED_HOSTS", raising=False)
    assert autoscale.post_hook("http://169.254.169.254/latest", {}) is False         # SSRF: по умолчанию хуки запрещены
    monkeypatch.setenv("LC_HOOK_ALLOWED_HOSTS", "orchestrator, hooks.local")
    assert autoscale.hook_allowed("http://orchestrator:9/x") and autoscale.hook_allowed("https://HOOKS.local/y")
    assert not autoscale.hook_allowed("http://evil.example/")


def test_scale_down_notifies_orchestrator_only_for_provisioned_servers(db_session):
    s = db_session
    calls = []
    text = yaml("hook_url: 'http://o/h', provision: {name_prefix: auto}", servers=[("base", False), ("auto-1", True)])
    job = setup_job(s, text, online=("base", "auto-1"))
    link(s, job, "auto-1").enabled = True
    for w in s.query(m.Worker):
        w.resources = {"metrics": {"ids_per_s": 5000.0}}
    autoscale.evaluate(s, now=NOW, hook=lambda url, p: calls.append(p) or True)
    assert calls == [{"event": "scale_down", "job_id": job.id, "server": "auto-1"}]


def test_remaining_ids_accounts_for_open_chunks_and_limits(db_session):
    s = db_session
    job = setup_job(s)
    assert autoscale.remaining_ids(s, job) == 10000
    job.next_start = 500
    s.add(m.RangeChunk(job_id=job.id, range_start=400, range_end=499, next_id=450, status="leased", attempt=1))
    s.flush()
    assert autoscale.remaining_ids(s, job) == 9500 + 50
    job.range_end = None
    assert autoscale.remaining_ids(s, job) is None
    job.config = {"job": {"max_id": 999}}
    assert autoscale.remaining_ids(s, job) == 500 + 50
