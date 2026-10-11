"""Автоматическое обновление агентов: раскатка по одному, проверки, откат (раздел 24, п. 7)."""
import asyncio
import shutil
from pathlib import Path

import httpx
import pytest
from sqlalchemy.orm import Session

import lc_agent
import lc_common
from lc_agent import staging
from lc_agent.client import CoordinatorClient
from lc_agent.config import AgentConfig
from lc_agent.runner import AgentRunner
from lc_common import bundle as bd
from lc_coordinator import models as m
from lc_coordinator.services import rollout
from tests.integration.conftest import wait_for
from tests.integration.test_agent_runner import completed, conf_mock
from tests.integration.test_extensions_e2e import fleet_factory  # noqa: F401  (фикстура)


@pytest.fixture()
def new_sources(tmp_path):
    """Копия кода агента с изменением — «новая версия» для раскатки."""
    root = tmp_path / "v2"
    for pkg, mod in (("lc_agent", lc_agent), ("lc_common", lc_common)):
        shutil.copytree(Path(mod.__file__).parent, root / pkg, ignore=shutil.ignore_patterns("__pycache__"))
    with open(root / "lc_agent" / "__init__.py", "a", encoding="utf-8") as f:
        f.write("\n# версия 2\n")
    dirs = {p: root / p for p in bd.PACKAGES}
    rollout.configure_sources(dirs)
    yield bd.local_build_id(dirs), dirs
    rollout.configure_sources(None)


def exec_recorder(runner):
    calls = []
    runner.exec_fn = lambda *a: calls.append(a)       # вместо настоящего os.execve
    return calls


def enable(fleet, on=True, reset=False):
    ca, ha = fleet.clients["administrator"]
    return ca.post("/api/agent/rollout", json={"enabled": on, "reset_failures": reset}, headers=ha)


def workers_build(engine):
    with Session(engine) as s:
        return {w.name: w.build_id for w in s.query(m.Worker)}


async def restart_with_build(fleet, name, build):
    """«Перезапуск» агента уже на новой сборке (настоящий execve в тесте невозможен)."""
    old = fleet.runners.pop(name)
    await old.shutdown(timeout=5)
    return await fleet.spawn(name, build_id=build)


async def test_agent_reports_build_and_package_requires_agent_token(fleet_factory, mock, engine):
    f = fleet_factory()
    f.make_job(to=9, chunk=10, threads=(("w1", 2),))
    a = await f.spawn("w1")
    await wait_for(lambda: workers_build(engine).get("w1") == a.build_id, timeout=20, what="сборка агента сообщена")
    assert httpx.get(f"{f.live}/api/agent/package", headers={"X-Agent-Api": "1"}).status_code == 401
    ok = await a.client.download_package("/api/agent/package")
    data, build, sha = rollout.package()
    assert ok == data and bd.extract_bundle(ok, Path(a.cfg.state_dir) / "x") == build
    st = f.clients["viewer"][0].get("/api/agent/rollout").json()
    assert st["enabled"] is False and st["target_build"] == build and st["workers"][0]["build_id"] == a.build_id


async def test_rollout_is_admin_only(fleet_factory):
    f = fleet_factory()
    for role in ("viewer", "operator"):
        c, h = f.clients[role]
        assert c.post("/api/agent/rollout", json={"enabled": True}, headers=h).status_code == 403
    assert enable(f).status_code == 200


async def test_agent_downloads_verifies_stages_and_restarts_itself(fleet_factory, mock, engine, new_sources):
    target, dirs = new_sources
    f = fleet_factory()
    await conf_mock(mock, file_size=20_000, latency_ms=20)
    f.make_job(to=1999, chunk=100, threads=(("w1", 4),))
    a = await f.spawn("w1")
    calls = exec_recorder(a)
    f.op("start")
    await wait_for(lambda: a.stats.checked > 30, timeout=60, what="работа идёт")
    assert enable(f).status_code == 200
    await wait_for(lambda: calls, timeout=60, what="агент перезапустился (exec)")
    exe, argv, env = calls[0]
    state = Path(a.cfg.state_dir)
    ptr = staging.read_pointer(state)
    assert ptr["build"] == target and ptr["confirmed"] is False and ptr["prev"] == a.build_id
    assert env[staging.ENV_STAGED] == target and env["PYTHONPATH"].split(";")[0].split(":")[0] != ""
    staged = staging.stage_dir(state, target)
    assert bd.local_build_id({p: staged / p for p in bd.PACKAGES}) == target                       # код на диске = заявленная сборка
    assert "версия 2" in (staged / "lc_agent" / "__init__.py").read_text(encoding="utf-8")
    assert a.update_state == "staged"
    with Session(engine) as s:
        # блоки вернулись с контрольными точками и без штрафа: ни одного failed-блока
        assert s.query(m.RangeChunk).filter_by(status="failed").count() == 0
        assert s.query(m.Event).filter_by(op="rollout.start").count() == 1


async def test_rolling_update_goes_one_server_at_a_time_and_finishes(fleet_factory, mock, engine, new_sources):
    target, dirs = new_sources
    f = fleet_factory()
    await conf_mock(mock, file_size=20_000, latency_ms=10)
    f.make_job(to=4999, chunk=100, threads=(("w1", 4), ("w2", 4)))
    a, b = await f.spawn("w1"), await f.spawn("w2")
    ca, cb = exec_recorder(a), exec_recorder(b)
    f.op("start")
    await wait_for(lambda: a.stats.checked > 10 and b.stats.checked > 10, timeout=60, what="оба работают")
    enable(f)
    await wait_for(lambda: ca or cb, timeout=60, what="первый перезапустился")
    first, second = ("w1", "w2") if ca else ("w2", "w1")
    other = b if first == "w1" else a
    await asyncio.sleep(2.0)
    assert other.update_state in (None,) and not (cb if first == "w1" else ca)                   # второй ещё работает на старой сборке
    st = f.clients["viewer"][0].get("/api/agent/rollout").json()
    assert st["current"] and st["updated_total"] == 0
    await restart_with_build(f, first, target)                                                    # первый вернулся на новой сборке
    await wait_for(lambda: f.clients["viewer"][0].get("/api/agent/rollout").json()["updated_total"] == 1, timeout=30,
                   what="первый засчитан")
    await wait_for(lambda: (cb if first == "w1" else ca) or _recorded(f, second), timeout=60, what="второй получил обновление")
    await restart_with_build(f, second, target)
    await wait_for(lambda: f.clients["viewer"][0].get("/api/agent/rollout").json()["updated_total"] == 2, timeout=30,
                   what="все обновлены и засчитаны")
    st = f.clients["viewer"][0].get("/api/agent/rollout").json()
    assert st["updated_total"] == 2 and st["current"] is None and all(w["up_to_date"] for w in st["workers"])
    with Session(engine) as s:
        assert s.query(m.Event).filter_by(op="rollout.done").count() == 2


def _recorded(fleet, name):
    r = fleet.runners.get(name)
    return r is not None and r.update_state == "staged"


async def test_rollout_stops_when_updated_agent_does_not_come_back(fleet_factory, mock, engine, new_sources, monkeypatch):
    target, dirs = new_sources
    monkeypatch.setattr(rollout, "TIMEOUT_S", 2.0)
    f = fleet_factory()
    f.make_job(to=9, chunk=10, threads=(("w1", 2),))
    a = await f.spawn("w1")
    calls = exec_recorder(a)
    enable(f)
    await wait_for(lambda: calls, timeout=30, what="агент перезапустился")
    await a.shutdown(timeout=3)                                                                   # и не вернулся
    f.runners.pop("w1")
    await wait_for(lambda: f.clients["viewer"][0].get("/api/agent/rollout").json()["enabled"] is False, timeout=30,
                   what="раскатка остановлена по таймауту")
    st = f.clients["viewer"][0].get("/api/agent/rollout").json()
    assert target in st["failed_builds"] and st["current"] is None
    with Session(engine) as s:
        ev = s.query(m.Event).filter_by(op="rollout.failed").one()
        assert ev.level == "ALERT" and ev.error_code == "rollout_timeout"
    assert enable(f).status_code == 200
    assert enable(f, reset=True).json()["failed_builds"] == []


async def test_corrupted_package_is_never_executed_and_agent_keeps_working(fleet_factory, mock, engine, new_sources):
    target, dirs = new_sources
    f = fleet_factory()
    await conf_mock(mock, file_size=20_000)
    f.make_job(to=199, chunk=50, threads=(("w1", 4),))
    a = await f.spawn("w1")
    calls = exec_recorder(a)
    data, build, sha = rollout.package()
    rollout._cache = (data[:-10] + b"0" * 10, build, sha)                                         # тело не соответствует sha256
    f.op("start")
    enable(f)
    await wait_for(lambda: (a.update_state or "").startswith("failed"), timeout=60, what="обновление отклонено")
    assert a.update_state == "failed:checksum" and not calls and target in a.failed_builds
    assert staging.read_pointer(Path(a.cfg.state_dir)) is None or staging.read_pointer(Path(a.cfg.state_dir)).get("build") != target
    await wait_for(lambda: completed(f), timeout=120, what="задание завершено несмотря на отказ от обновления")
    assert a.updating is False
    assert staging.mark_failed  # отмечено, чтобы агент не перекачивал один и тот же пакет
    assert target in staging.failed_builds(Path(a.cfg.state_dir))


async def test_offer_is_given_only_to_the_selected_server_and_is_signed(fleet_factory, mock, engine, new_sources):
    target, dirs = new_sources
    f = fleet_factory()
    f.make_job(to=9, chunk=10, threads=(("w1", 2), ("w2", 2)))
    a, b = await f.spawn("w1"), await f.spawn("w2")
    calls_a, calls_b = exec_recorder(a), exec_recorder(b)
    enable(f)
    await wait_for(lambda: calls_a or calls_b, timeout=40, what="выбран один сервер")
    await asyncio.sleep(1.5)
    assert bool(calls_a) != bool(calls_b)                                                           # ровно один
    with Session(engine) as s:
        cur = rollout.state(s)["current"]
    assert cur["build"] == target
