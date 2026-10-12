"""Прогноз заполнения диска в API, предупреждениях и при выдаче блоков (раздел 24, п. 11); управление скоростью в БД."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.services import alerts, bandwidth, forecast
from tests.integration.conftest import AGENT_HDR  # noqa: F401

GIB = 1024 ** 3


def feed(engine, worker_name, rate_bps, start_free=50 * GIB, points=20, step_s=15):
    """Метрики за последние минуты: свободное место убывает с постоянной скоростью."""
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name=worker_name).one()
        now = s.scalar(select(func.now()))
        for i in range(points):
            age = (points - 1 - i) * step_s
            s.add(m.WorkerMetric(worker_id=w.id, ts=now - timedelta(seconds=age),
                                 disk_free=int(start_free - rate_bps * i * step_s)))
        s.commit()
        return str(w.id)


def test_worker_api_exposes_forecast(env, engine):
    wid = feed(engine, "w1", rate_bps=10_000_000)
    r = env.clients["viewer"][0].get(f"/api/workers/{wid}").json()
    fc = r["disk_forecast"]
    assert fc["slope_bps"] == pytest.approx(-10_000_000, rel=0.01) and fc["r2"] > 0.99
    assert fc["eta_reserve_s"] == pytest.approx((fc["free_bytes"] - 5 * GIB) / 10_000_000, rel=0.02)     # резерв w1 = 5 ГБ
    other = next(w for w in env.clients["viewer"][0].get("/api/workers").json() if w["name"] == "w2")
    assert other["disk_forecast"] is None                                                                  # данных нет — прогноза нет


def test_alert_opens_when_reserve_will_be_exhausted_soon_and_closes_when_it_recovers(env, engine):
    feed(engine, "w1", rate_bps=60_000_000, start_free=20 * GIB)             # ~ 5 ГБ запас -> ~ 4 мин до резерва
    with Session(engine) as s:
        alerts.evaluate(s)
        s.commit()
        opened = [e for e in alerts.open_alerts(s) if e.error_code == "disk_forecast"]
        assert len(opened) == 1 and "w1" in opened[0].message and opened[0].level == "ALERT"
        s.query(m.WorkerMetric).delete()
        s.commit()
        alerts.evaluate(s)
        s.commit()
        assert not [e for e in alerts.open_alerts(s) if e.error_code == "disk_forecast"]


def test_slow_consumption_does_not_alert(env, engine):
    feed(engine, "w1", rate_bps=1_000, start_free=500 * GIB)
    with Session(engine) as s:
        alerts.evaluate(s)
        assert not [e for e in alerts.open_alerts(s) if e.error_code == "disk_forecast"]


def test_lease_is_paused_when_disk_will_be_full_within_seconds(env, engine):
    # 8 ГБ свободно при резерве 5 ГБ и расходе 100 МБ/с -> ~ 30 с до резерва (< 90 с) => блоки не выдаются заранее
    feed(engine, "w1", rate_bps=100_000_000, start_free=int(8.5 * GIB), points=6, step_s=10)
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="w1").one()
        w.resources = {"free_disk_gb": 8.0, "disk_free": int(8 * GIB)}
        s.commit()
    r = env.agents["w1"].lease()
    assert r.status_code == 204 and r.headers["x-lease-denied"] == "disk_forecast"
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="lease.denied", error_code="disk_forecast").count() == 1
    assert env.agents["w2"].lease().status_code == 200                                                    # другой сервер не затронут


def test_lease_resumes_when_consumption_stops(env, engine):
    feed(engine, "w1", rate_bps=100_000_000, start_free=int(8.5 * GIB), points=6, step_s=10)
    with Session(engine) as s:
        s.query(m.Worker).filter_by(name="w1").one().resources = {"free_disk_gb": 30.0, "disk_free": 30 * GIB}
        s.commit()
    assert env.agents["w1"].lease().status_code == 204
    with Session(engine) as s:
        s.query(m.WorkerMetric).delete()
        s.commit()
    feed(engine, "w1", rate_bps=0, start_free=40 * GIB)
    r = env.agents["w1"].lease()
    assert r.status_code == 200, r.headers.get("x-lease-denied")


# ------------------------------------------------------------------ контроллер пропускной способности (БД)

def job_with_bw(env, engine, limit=80, auto=False):
    co, ho = env.clients["operator"]
    co.patch(f"/api/jobs/{env.job_id}/live", json={"bandwidth_limit_mbps": limit, "bandwidth_auto": auto}, headers=ho)
    with Session(engine) as s:
        for w in s.query(m.Worker):
            w.status = "online"
        s.commit()


def shares(engine):
    with Session(engine) as s:
        return {w.name: l.bandwidth_bps for l, w in s.query(m.JobWorker, m.Worker).join(m.Worker)}


def set_res(engine, name, **metrics):
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name=name).one()
        res = dict(w.resources or {})
        res["metrics"] = {**res.get("metrics", {}), **metrics}
        res["active_downloads"] = metrics.pop("_active", [{"item_id": 1}])
        w.resources = res
        s.commit()


def test_controller_splits_cap_equally_between_busy_servers_and_bumps_config_version(env, engine):
    job_with_bw(env, engine, limit=80)
    with Session(engine) as s:
        before = {w.name: w.config_version for w in s.query(m.Worker)}
        assert bandwidth.evaluate(s) == 1
        s.commit()
    sh = shares(engine)
    cap = 80 * bandwidth.MBIT
    assert sh["w1"] == sh["w2"] == sh["w3"] == pytest.approx(cap / 3)
    with Session(engine) as s:
        for w in s.query(m.Worker):
            assert w.config_version > before[w.name] and w.desired["bandwidth_bps"] == int(cap / 3)


def test_controller_is_quiet_when_nothing_changes_and_adjusts_when_a_server_goes_offline(env, engine):
    job_with_bw(env, engine, limit=60)
    with Session(engine) as s:
        bandwidth.evaluate(s)
        s.commit()
        v = {w.name: w.config_version for w in s.query(m.Worker)}
        assert bandwidth.evaluate(s) == 0                                  # без изменений версия конфигурации не растёт
        s.commit()
        assert {w.name: w.config_version for w in s.query(m.Worker)} == v
        s.query(m.Worker).filter_by(name="w3").one().status = "offline"
        s.commit()
        assert bandwidth.evaluate(s) == 1
        s.commit()
    sh = shares(engine)
    assert sh["w1"] == sh["w2"] == pytest.approx(30 * bandwidth.MBIT)


def test_server_using_less_than_its_share_donates_the_rest(env, engine):
    job_with_bw(env, engine, limit=90)
    with Session(engine) as s:
        bandwidth.evaluate(s)
        s.commit()
    share = shares(engine)["w1"]
    set_res(engine, "w1", download_bps=share * 0.1)                          # w1 использует 10 % доли
    set_res(engine, "w2", download_bps=share)
    set_res(engine, "w3", download_bps=share)
    with Session(engine) as s:
        assert bandwidth.evaluate(s) == 1
        s.commit()
    sh = shares(engine)
    assert sh["w1"] == pytest.approx(share * 0.1 * 1.25, rel=0.01)
    assert sh["w2"] == sh["w3"] > share                                      # запас перешёл голодным серверам
    assert sum(sh.values()) <= 90 * bandwidth.MBIT * 1.0001


def test_auto_mode_lowers_cap_on_429_and_raises_it_back(env, engine):
    job_with_bw(env, engine, limit=80, auto=True)
    ceiling = 80 * bandwidth.MBIT
    for n in ("w1", "w2", "w3"):
        set_res(engine, n, window_requests=100, window_429=30, download_bps=0)
    with Session(engine) as s:
        bandwidth.evaluate(s)
        s.commit()
        snap = bandwidth.snapshot(s, s.get(m.Job, env.job_id))
    assert snap["effective_mbps"] < 80 and sum(shares(engine).values()) < ceiling * 0.75
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="bandwidth.adjust", result="down").count() >= 1
    co, ho = env.clients["operator"]
    co.patch(f"/api/jobs/{env.job_id}/live", json={"bandwidth_limit_mbps": 0}, headers=ho)
    with Session(engine) as s:
        bandwidth.evaluate(s)
        s.commit()
    assert all(v is None for v in shares(engine).values())                   # потолок снят — ограничений нет
    assert all(w["desired"]["bandwidth_bps"] is None for w in env.clients["viewer"][0].get("/api/workers").json())


def test_no_cap_means_no_limits_and_validation(env, engine):
    co, ho = env.clients["operator"]
    assert co.patch(f"/api/jobs/{env.job_id}/live", json={"bandwidth_limit_mbps": -5}, headers=ho).status_code == 400
    with Session(engine) as s:
        assert bandwidth.evaluate(s) == 0
    assert all(w["desired"].get("bandwidth_bps") is None for w in env.clients["viewer"][0].get("/api/workers").json())


def test_idle_slack_stays_available_so_a_lone_server_keeps_the_whole_cap(env, engine):
    """Единственный активный сервер при малой фактической скорости не должен получать долю меньше потолка (отдавать некому)."""
    job_with_bw(env, engine, limit=80)
    with Session(engine) as s:
        for name in ("w2", "w3"):
            s.query(m.Worker).filter_by(name=name).one().status = "offline"
        bandwidth.evaluate(s)
        s.commit()
    set_res(engine, "w1", download_bps=1000.0)                                   # почти ничего не качает
    with Session(engine) as s:
        bandwidth.evaluate(s)
        s.commit()
    assert shares(engine)["w1"] == pytest.approx(80 * bandwidth.MBIT)            # весь потолок, а не «факт × 1,25»
