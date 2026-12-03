import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from tests.conftest import JOB_YAML, PASSWORDS
from tests.integration.conftest import ENV_YAML

GB = 1024 ** 3
XSS = "<script>alert(1)</script>"


def login_form(app, role):
    c = TestClient(app, base_url="https://testserver", follow_redirects=False)
    r = c.post("/login", data={"username": role, "password": PASSWORDS[role]})
    return c, r


def csrf_of(client):
    html = client.get("/").text
    return re.search(r'name="_csrf" value="([^"]+)"', html).group(1)             # скрытое поле любой формы (сайт без JavaScript)


def test_login_flow_and_redirects(lc_app):
    c = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    r = c.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200 and "Вход" in c.get("/login").text
    bad = c.post("/login", data={"username": "viewer", "password": "nope"})
    assert bad.status_code == 303 and bad.headers["location"] == "/login?error=1"
    ok = c.post("/login", data={"username": "viewer", "password": PASSWORDS["viewer"]})
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    assert "httponly" in ok.headers["set-cookie"].lower() and "samesite=strict" in ok.headers["set-cookie"].lower()
    assert c.get("/").status_code == 200


def test_login_rate_limited(lc_app):
    c = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    for _ in range(5):
        c.post("/login", data={"username": "viewer", "password": "bad"})
    r = c.post("/login", data={"username": "viewer", "password": PASSWORDS["viewer"]})
    assert r.status_code == 429


def test_pages_security_headers_and_no_inline_scripts(lc_app):
    c, _ = login_form(lc_app, "administrator")
    for path in ("/", "/workers", "/jobs", "/items", "/logs", "/audit", "/login"):
        r = c.get(path)
        assert r.status_code == 200, path
        csp = r.headers["content-security-policy"]
        assert "script-src 'none'" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
        assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
        assert "<script" not in r.text.lower() and "onclick=" not in r.text.lower(), path       # на сайте нет JavaScript вообще
        assert 'style="' not in r.text, path                                          # нет inline-стилей
        assert 'name="viewport"' in r.text                                            # адаптивная вёрстка
    assert c.get("/static/app.css").status_code == 200
    for js in ("app.js", "terminal.js", "theme.js"):
        assert c.get(f"/static/{js}").status_code == 404, js                          # JavaScript-файлов в проекте нет


def test_refresh_interval_is_at_most_5_seconds(lc_app):
    """Раздел 18: оперативные метрики обновляются не реже раза в 5 с — страница перезагружает себя (meta refresh), без скриптов."""
    c, _ = login_form(lc_app, "viewer")
    for path in ("/", "/workers"):
        ivs = [int(x) for x in re.findall(r'http-equiv="refresh" content="(\d+)', c.get(path).text)]
        assert ivs and all(0 < i <= 5 for i in ivs), path


def test_role_gating_of_pages_and_actions(lc_app, clients):
    cv, _ = login_form(lc_app, "viewer")
    co, _ = login_form(lc_app, "operator")
    assert cv.get("/audit").status_code == 403 and co.get("/audit").status_code == 403
    assert "Управление" not in cv.get("/jobs").text and "Создать задание" not in cv.get("/jobs").text
    assert "Создать задание" in co.get("/jobs").text
    r = cv.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers={"X-CSRF-Token": csrf_of(cv)})
    assert r.status_code == 403


def test_csrf_on_ui_actions(lc_app):
    co, _ = login_form(lc_app, "operator")
    assert co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}).status_code == 403
    assert co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers={"X-CSRF-Token": "x"}).status_code == 403
    r = co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML, "name": "web"}, headers={"X-CSRF-Token": csrf_of(co)})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["redirect"].startswith("/jobs/")
    assert set(r.json()["enrollment_tokens"]) == {"w1", "w2"}


def test_ui_create_validation_errors_are_readable(lc_app):
    co, _ = login_form(lc_app, "operator")
    h = {"X-CSRF-Token": csrf_of(co)}
    bad = JOB_YAML.replace("{from: 0, to: 99}", "{from: 9, to: 3}")
    r = co.post("/ui/jobs/create", json={"config_yaml": bad}, headers=h)
    assert r.status_code == 422 and "A <= B" in r.json()["message"]
    assert co.post("/ui/jobs/create", json={"config_yaml": "job: ["}, headers=h).status_code == 422


def test_job_controls_from_ui(lc_app, clients, engine):
    co, _ = login_form(lc_app, "operator")
    h = {"X-CSRF-Token": csrf_of(co)}
    jid = co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers=h).json()["redirect"].split("/")[-1]
    page = co.get(f"/jobs/{jid}")
    assert page.status_code == 200 and "Мягкая пауза" in page.text and "Остановить" in page.text
    for action, state in (("start", "running"), ("pause", "paused"), ("resume", "running"), ("stop", "stopped")):
        r = co.post(f"/ui/jobs/{jid}/{action}", headers=h)
        assert r.status_code == 200 and state in r.json()["message"], (action, r.text)
    assert co.post(f"/ui/jobs/{jid}/pause", headers=h).status_code == 409              # недопустимый переход -> понятная ошибка
    r = co.post(f"/ui/jobs/{jid}/live", json={"threads": {"w1": 7}, "global_rate_limit_rps": 9}, headers=h)
    assert r.status_code == 200
    with Session(engine) as s:
        assert s.query(m.Worker).filter_by(name="w1").one().desired["threads"] == 7


def test_add_server_requires_admin(lc_app):
    co, _ = login_form(lc_app, "operator")
    ca, _ = login_form(lc_app, "administrator")
    jid = co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers={"X-CSRF-Token": csrf_of(co)}).json()["redirect"].split("/")[-1]
    new = {"name": "w9", "host": "h9", "ssh_key": "/k", "storage_path": "/d", "threads": 2}
    assert co.post(f"/ui/jobs/{jid}/servers", json=new, headers={"X-CSRF-Token": csrf_of(co)}).status_code == 403
    r = ca.post(f"/ui/jobs/{jid}/servers", json=new, headers={"X-CSRF-Token": csrf_of(ca)})
    assert r.status_code == 200 and r.json()["enrollment_token"]
    page = ca.get(f"/jobs/{jid}").text
    assert "w9" in page and "Добавить сервер" in page


def seed_dashboard(engine, open_range=False):
    with Session(engine) as s:
        from lc_coordinator.config import JobConfig
        from lc_coordinator.services import jobs as jobsvc
        yaml = ENV_YAML if not open_range else ENV_YAML.replace("{from: 0, to: 999}", "{from: 0}")
        job, _ = jobsvc.create_job(s, JobConfig.load_yaml(yaml), user=None)
        jobsvc.start(s, job.id)
        w1 = s.query(m.Worker).filter_by(name="w1").one()
        w1.status, w1.last_heartbeat_at = "online", datetime.now(timezone.utc)
        w1.agent_version = "1.0.0"
        w1.resources = {"cpu_percent": 41.5, "load1": 1.25, "ram_total": 8 * GB, "ram_used": 3 * GB, "ram_pct": 37.5,
                        "disk_total": 500 * GB, "disk_free": 120 * GB, "net_in_bps": 2e6, "net_out_bps": 1e5,
                        "disk_read_bps": 5e6, "disk_write_bps": 9e6, "agent_uptime_s": 3725, "active_checks": 5,
                        "active_downloads": [{"item_id": 40, "title": XSS, "bytes_done": 500, "bytes_total": 1000, "speed_bps": 2048}],
                        "metrics": {"ids_per_s": 12.5, "download_bps": 2048, "final_errors": 3, "retries": 7,
                                    "http_status": {"200": 10, "404": 90}}}
        s.add(m.RangeChunk(job_id=job.id, range_start=0, range_end=99, next_id=40, status="leased", leased_by=w1.id,
                           lease_expires_at=datetime.now(timezone.utc) + timedelta(hours=1)))   # аренда не истекает: фоновые циклы не вернут блок
        ch = s.query(m.RangeChunk).one()
        s.flush()
        for i, st in enumerate(["completed", "not_found", "failed", "skipped", "found"]):
            it = m.Item(job_id=job.id, external_id=i, status=st, chunk_id=ch.id, worker_id=w1.id)
            s.add(it)
            s.flush()
            if st in ("completed", "found"):
                s.add(m.MediaMetadata(item_id=it.id, title=XSS if st == "found" else "ok", size=10))
        s.add(m.WorkerMetric(worker_id=w1.id, cpu_percent=40.0, ids_per_s=12.5, download_bps=2048))
        s.add(m.WorkerMetric(worker_id=w1.id, cpu_percent=45.0, ids_per_s=14.0, download_bps=1024))
        s.add(m.Event(op="job.test", job_id=job.id, level="ERROR", component="agent", message=XSS, error_code="parse_error"))
        s.commit()
        return job.id, w1.id


def test_dashboard_fragment_contains_all_required_metrics(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    html = c.get(f"/ui/f/dashboard?job={jid}").text
    for label in ("Глобальный прогресс", "Обработано идентификаторов", "Найдено материалов", "Загружено файлов", "Ошибок",
                  "Скорость обработки", "Скорость загрузки", "Объём загруженного", "Оставшееся время",
                  "Активные серверы", "Активные потоки", "диапазон: [0, 999]"):
        assert label in html, label
    assert 'data-eta="indeterminate"' not in html                                       # конечный диапазон: ETA считается
    assert "<progress" in html and "w1" in html


def test_infinite_range_shows_indeterminate_eta(lc_app, engine):
    jid, _ = seed_dashboard(engine, open_range=True)
    c, _ = login_form(lc_app, "viewer")
    html = c.get(f"/ui/f/dashboard?job={jid}").text
    assert 'data-eta="indeterminate"' in html and "неопределённо" in html               # раздел 11.1
    assert "диапазон: [0, ∞)" in html


def test_workers_fragment_shows_everything_from_section_11_2(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    html = c.get("/ui/f/workers").text
    for label in ("w1", "online", "1.0.0", "Heartbeat", "Текущий блок", "0–99", "Потоки", "Активные проверки",
                  "Активные загрузки", "Скорость загрузки", "CPU / load", "41.5", "RAM", "3.0 ГБ из 8.0 ГБ", "Диск",
                  "120.0 ГБ из 500.0 ГБ", "Сеть", "Диск I/O", "Ошибки", "Время работы", "1ч 2м 5с"):
        assert label in html, label
    assert "#40" in html and "50.0" in html                                             # прогресс файла 500/1000


def test_untrusted_text_is_escaped_everywhere(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    c, _ = login_form(lc_app, "administrator")
    pages = [c.get("/ui/f/workers").text, c.get(f"/ui/f/worker/{wid}").text, c.get(f"/items?job={jid}").text,
             c.get(f"/logs?job={jid}").text, c.get(f"/jobs/{jid}").text, c.get("/audit").text]
    for html in pages:
        assert XSS not in html                                                          # XSS: <script> не попадает в разметку
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in pages[2] and "&lt;script&gt;" in pages[3]


def test_worker_detail_has_history_sparklines(lc_app, engine):
    jid, wid = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    html = c.get(f"/ui/f/worker/{wid}").text
    assert "<polyline" in html and "Динамика за 15 минут" in html and "404: 90" in html
    assert c.get(f"/workers/{wid}").status_code == 200
    assert c.get("/workers/00000000-0000-0000-0000-000000000000").status_code == 404


def test_items_page_filters_and_export_links(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    html = c.get(f"/items?job={jid}&status=completed,failed&worker=w1").text
    assert "Найдено: <strong>2</strong>" in html
    assert f"/api/jobs/{jid}/items?format=csv" in html and "status=completed,failed" in html
    assert "неизвестный статус" in c.get(f"/items?job={jid}&status=bogus").text


def test_logs_page_filters(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    assert "job.test" in c.get(f"/logs?job={jid}&level=ERROR").text
    assert "job.test" not in c.get(f"/logs?job={jid}&level=INFO&q=zzz").text
    assert "job.test" in c.get(f"/logs?job={jid}&status=parse_error").text
    assert "job.test" in c.get(f"/logs?item=&since=2020-01-01T00:00&until=2100-01-01T00:00").text


def test_audit_page_shows_user_actions(lc_app, engine):
    co, _ = login_form(lc_app, "operator")
    co.post("/ui/jobs/create", json={"config_yaml": JOB_YAML}, headers={"X-CSRF-Token": csrf_of(co)})
    ca, _ = login_form(lc_app, "administrator")
    html = ca.get("/audit?actor=operator").text
    assert "job.create" in html and "operator" in html


def test_html_forms_with_empty_fields_do_not_fail(lc_app, engine):
    """Браузер отправляет пустые поля GET-форм как `name=`: это «не задано», а не ошибка."""
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "administrator")
    assert c.get(f"/items?job={jid}&status=&worker=&from_id=&to_id=&q=").status_code == 200
    assert c.get("/logs?job=&worker=&item=&level=&status=&q=&since=&until=").status_code == 200
    assert c.get("/?job=").status_code == 200 and c.get("/ui/f/workers?job=").status_code == 200
    assert c.get("/logs?item=abc").status_code == 422 and c.get("/logs?worker=zzz").status_code == 422


def test_servers_show_real_hostname_and_address(lc_app, engine):
    """Имя хоста и IP, о которых сообщил сам агент, видны на панели и в карточке сервера."""
    jid, wid = seed_dashboard(engine)
    with Session(engine) as s:
        w = s.query(m.Worker).filter_by(name="w1").one()
        w.resources = {**(w.resources or {}), "hostname": "worker-7"}
        w.last_addr = "192.168.0.77"
        s.commit()
    c, _ = login_form(lc_app, "viewer")
    for html in (c.get("/ui/f/workers").text, c.get(f"/ui/f/dashboard?job={jid}").text):
        assert "192.168.0.77" in html and "worker-7" in html


# ------------------------------------------------------------ упрощённый интерфейс: серверы и задания «в один клик»

def _add_srv(client, name="s1", host="10.0.0.1", **kw):
    return client.post("/ui/servers/add", json={"name": name, "host": host, "install": False, **kw},
                       headers={"X-CSRF-Token": csrf_of(client)})


def test_simple_add_server_and_job_without_yaml(lc_app, engine):
    ca, _ = login_form(lc_app, "administrator")
    co, _ = login_form(lc_app, "operator")
    assert _add_srv(co).status_code == 403                                       # только администратор
    r = _add_srv(ca, "s1", "10.0.0.1", threads=4)
    assert r.status_code == 200 and r.json()["ok"] and r.json()["enrollment_token"]
    assert _add_srv(ca, "s2", "10.0.0.2").status_code == 200
    assert _add_srv(ca, "s3", "").status_code == 422                             # пустой адрес — понятная ошибка
    page = ca.get("/workers").text
    assert "Добавить агента" in page and 'href="/workers/new"' in page
    assert 'action="/ui/servers/add"' in ca.get("/workers/new").text and co.get("/workers/new").status_code == 403
    assert "Добавить агента" not in co.get("/workers").text                      # оператору форма не нужна
    jobs = co.get("/jobs").text
    assert 'name="srv::s1"' in jobs and 'name="srv::s2"' in jobs and 'action="/ui/jobs/create-simple"' in jobs

    h = {"X-CSRF-Token": csrf_of(co)}
    assert co.post("/ui/jobs/create-simple", json={"range_from": 0, "range_to": 99}, headers=h).status_code == 400  # без серверов
    r = co.post("/ui/jobs/create-simple", headers=h, json={
        "name": "простое", "range_from": 5, "range_to": 99, "srv": {"s1": "on"}, "thr": {"s1": 3}, "rate": 2.5})
    assert r.status_code == 200 and r.json()["redirect"].startswith("/jobs/"), r.text
    jid = int(r.json()["redirect"].split("/")[-1])
    bad = co.post("/ui/jobs/create-simple", headers=h, json={"range_from": 9, "range_to": 3, "srv": {"s1": "on"}})
    assert bad.status_code == 422 and "A <= B" in bad.json()["message"]
    assert co.post("/ui/jobs/create-simple", headers=h, json={"range_from": 0, "srv": {"нет": "on"}}).status_code == 404

    with Session(engine) as s:
        job = s.get(m.Job, jid)
        assert (job.range_start, job.range_end) == (5, 99) and job.config["job"]["global_rate_limit_rps"] == 2.5
        assert sorted(w.name for w in s.query(m.Worker).all()) == ["s1", "s2"]         # s2 в задание не вошёл
        assert s.query(m.JobWorker).filter_by(job_id=jid).one().threads == 3

    # второй сервер из реестра подключается к уже созданному заданию одним действием
    page = co.get(f"/jobs/{jid}").text
    assert 'value="s2"' in page and 'action="/ui/jobs/%d/attach"' % jid in page
    assert co.post(f"/ui/jobs/{jid}/attach", headers=h, json={"name": "s2", "threads": 2}).status_code == 200
    assert 'value="s2"' not in co.get(f"/jobs/{jid}").text                       # уже в задании
    assert co.post(f"/ui/jobs/{jid}/attach", headers=h, json={"name": "нет"}).status_code == 404
    with Session(engine) as s:
        assert s.query(m.JobWorker).filter_by(job_id=jid).count() == 2


def test_api_post_workers_registers_server(lc_app):
    ca, _ = login_form(lc_app, "administrator")
    co, _ = login_form(lc_app, "operator")
    body = {"name": "api1", "host": "10.1.1.1", "ssh_key": "/k", "storage_path": "/d", "threads": 2}
    assert co.post("/api/workers", json=body, headers={"X-CSRF-Token": csrf_of(co)}).status_code == 403
    r = ca.post("/api/workers", json=body, headers={"X-CSRF-Token": csrf_of(ca)})
    assert r.status_code == 201 and r.json()["name"] == "api1" and r.json()["enrollment_token"]
    again = ca.post("/api/workers", json=body, headers={"X-CSRF-Token": csrf_of(ca)})
    assert again.status_code == 201 and again.json()["name"] == "api1"            # повторное добавление не создаёт дубль


# ------------------------------------------------------------ понятный интерфейс для показа

def test_statuses_are_shown_in_russian_with_spec_code_in_tooltip(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    html = c.get(f"/ui/f/dashboard?job={jid}").text
    assert ">работает<" in html and 'title="код: running"' in html                     # состояние задания
    assert ">на связи<" in html and 'title="код: online"' in html                      # состояние сервера
    assert 'method="post"' not in html and "/ui/jobs/" not in html                       # наблюдателю кнопки не показываются
    workers = c.get("/ui/f/workers").text
    assert ">на связи<" in workers


def test_dashboard_has_controls_and_next_step_hint_for_operator(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    co, _ = login_form(lc_app, "operator")
    html = co.get(f"/ui/f/dashboard?job={jid}").text
    assert f'action="/ui/jobs/{jid}/pause"' in html and re.search(r'href="/confirm\?p=[^"]+"[^>]*>■ Остановить</a>', html)
    assert f'action="/ui/jobs/{jid}/start"' not in html                             # уже запущено
    assert 'class="hint"' in html
    r = co.post(f"/ui/jobs/{jid}/pause", headers={"X-CSRF-Token": csrf_of(co)})
    assert r.status_code == 200 and "pausing" in r.json()["message"] and "ставится на паузу" in r.json()["message"]
    html = co.get(f"/ui/f/dashboard?job={jid}").text
    assert "Серверы дорабатывают начатое" in html and "■ Остановить</a>" in html   # мягкая пауза: ждём агентов
    assert f'action="/ui/jobs/{jid}/pause"' not in html


def test_menu_keeps_log_and_audit_visible_and_results_have_quick_filters(lc_app, engine):
    jid, _ = seed_dashboard(engine)
    ca, _ = login_form(lc_app, "administrator")
    cv, _ = login_form(lc_app, "viewer")
    nav = ca.get("/").text
    assert nav.count('<nav class="nav"') == 1 and 'href="/more"' in nav and 'href="/library"' in nav       # в меню 4 пункта и «Ещё»
    assert "<details" not in nav                                                                          # выпадающий список на CSS: обновление страницы его не схлопывает
    menu = nav.split('class="dd-menu"')[1].split("</div>")[0]                                             # остальное — в выпадающем списке «Ещё»
    assert all(f'href="{p}"' in menu for p in ("/items", "/logs", "/audit", "/traces", "/system"))
    vmenu = cv.get("/").text.split('class="dd-menu"')[1].split("</div>")[0]
    assert 'href="/logs"' in vmenu and 'href="/audit"' not in vmenu and 'href="/system"' not in vmenu    # пункты зависят от роли
    more = ca.get("/more").text
    assert all(f'href="{p}"' in more for p in ("/items", "/logs", "/audit", "/traces", "/system"))
    vmore = cv.get("/more").text
    assert 'href="/logs"' in vmore and 'href="/items"' in vmore and 'href="/audit"' not in vmore and 'href="/system"' not in vmore  # роли
    items = cv.get(f"/items?job={jid}").text
    assert f"/items?job={jid}&status=completed" in items and "скачанные" in items
    for path in ("/", "/workers", "/jobs", "/items", "/logs", "/audit"):
        assert 'class="lead"' in ca.get(path).text, path                                # пояснение под заголовком


def test_offline_server_does_not_show_stale_download_progress(lc_app, engine):
    """Сервер без связи не должен выглядеть «качающим»: показывается последний снимок, но не прогресс файлов."""
    jid, wid = seed_dashboard(engine)
    c, _ = login_form(lc_app, "viewer")
    assert "<progress" in c.get("/ui/f/workers").text                          # на связи: прогресс виден
    with Session(engine) as s:
        s.get(m.Worker, wid).status = "offline"
        s.commit()
    html = c.get("/ui/f/workers").text
    assert "нет связи" in html and "данные устарели" in html and "<progress" not in html


def test_simple_job_splits_a_small_range_into_blocks_for_every_server(lc_app, engine):
    """Блок по умолчанию подбирается по диапазону: диапазон в 501 ID на трёх серверах — не один блок на 1000 ID."""
    from lc_coordinator.services import jobs as jobsvc

    assert jobsvc.auto_chunk_size(1000, 1500, 3) == 56 and jobsvc.auto_chunk_size(0, 99, 3) == 12
    assert jobsvc.auto_chunk_size(0, 5, 3) == 10 and jobsvc.auto_chunk_size(0, 10**9, 3) == 1000 and jobsvc.auto_chunk_size(0, None, 3) == 1000
    ca, _ = login_form(lc_app, "administrator")
    for n in ("a1", "a2", "a3"):
        assert _add_srv(ca, n, f"10.0.0.{n[-1]}").status_code == 200
    r = ca.post("/ui/jobs/create-simple", headers={"X-CSRF-Token": csrf_of(ca)}, json={
        "range_from": 1000, "range_to": 1500, "srv": {"a1": "on", "a2": "on", "a3": "on"}})
    assert r.status_code == 200, r.text
    with Session(engine) as s:
        job = s.query(m.Job).one()
        assert job.chunk_size == 56


def test_delete_worker_button_confirms_releases_chunks_closes_alerts_and_preserves_history(lc_app, engine):
    from types import SimpleNamespace
    from lc_coordinator.services import alerts as alertsvc
    from lc_coordinator.services import jobs as jobsvc

    jid, wid = seed_dashboard(engine)
    with Session(engine) as s:
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        s.get(m.Job, jid).started_at = old
        for row in s.query(m.Item).filter_by(job_id=jid):
            row.updated_at = old
        it = s.query(m.Item).filter_by(job_id=jid, external_id=0).one()
        dl = m.Download(item_id=it.id, worker_id=wid, attempt=1, status="completed")
        s.add(dl)
        s.flush()
        s.add(m.FileRec(download_id=dl.id, storage_path="/data/videos/00/0.mp4", size=123, server_name="w1"))
        s.add(m.Event(level="ALERT", component="coordinator", op="alert.open", worker_id=wid,
                      error_code="heartbeat_lost", result="open", message="w1: нет heartbeat",
                      data={"key": "heartbeat_lost:w1", "code": "heartbeat_lost", "subject": "w1"}))
        s.add(m.Event(level="ALERT", component="coordinator", op="alert.open", job_id=jid,
                      error_code="job_stalled", result="open", message="задание не движется",
                      data={"key": f"job_stalled:{jid}", "code": "job_stalled", "subject": str(jid)}))
        w2_id = s.query(m.Worker).filter_by(name="w2").one().id
        s.commit()

    cv, _ = login_form(lc_app, "viewer")
    co, _ = login_form(lc_app, "operator")
    ca, _ = login_form(lc_app, "administrator")

    # наблюдателю и оператору кнопка удаления недоступна и маршрут закрыт 403
    for c in (cv, co):
        assert "/delete" not in c.get("/workers").text
        assert c.post(f"/ui/workers/{wid}/delete", headers={"X-CSRF-Token": csrf_of(c)}).status_code == 403

    # без CSRF удаление отклоняется
    assert ca.post(f"/ui/workers/{wid}/delete").status_code == 403

    # администратор видит кнопку удаления и на карточке списка /workers (и online, и offline), и на /workers/{id}
    for path in ("/workers", f"/workers/{wid}"):
        page = ca.get(path).text
        assert "<details" not in page and "<script" not in page.lower()
        assert page.count(">Удалить</a>") >= (3 if path == "/workers" else 1)

    detail_html = ca.get(f"/workers/{wid}").text
    m_conf = re.search(r'<a class="btn danger" href="(/confirm\?p=[^"]+)"[^>]*>Удалить</a>', detail_html)
    assert m_conf
    ask_url = m_conf.group(1).replace("&amp;", "&")
    ask = ca.get(ask_url)
    assert ask.status_code == 200 and "Вы уверены?" in ask.text and "Да, удалить" in ask.text
    assert "w1" in ask.text and "refresh" not in ask.text and f'action="/ui/workers/{wid}/delete"' in ask.text

    # удаление со страницы /workers/{id} возвращает на /workers (не на удалённый 404 URL)
    r = ca.post(f"/ui/workers/{wid}/delete",
                data={"_csrf": csrf_of(ca), "_back": f"/workers/{wid}"},
                headers={"Referer": "https://testserver" + ask_url})
    assert r.status_code == 303 and r.headers["location"].startswith("/workers?flash=") and "fok=1" in r.headers["location"]
    assert ca.get(f"/workers/{wid}").status_code == 404
    assert f"/ui/workers/{wid}/" not in ca.get("/workers").text

    # повторное удаление или несуществующий сервер — 404, без падения
    assert ca.post(f"/ui/workers/{wid}/delete", headers={"X-CSRF-Token": csrf_of(ca)}).status_code == 404

    with Session(engine) as s:
        assert s.get(m.Worker, wid) is None
        assert s.query(m.JobWorker).filter_by(worker_id=wid).count() == 0
        assert s.query(m.WorkerMetric).filter_by(worker_id=wid).count() == 0
        ch = s.query(m.RangeChunk).filter_by(job_id=jid).one()
        assert ch.status == "queued" and ch.leased_by is None and ch.lease_expires_at is None and ch.attempt == 2
        assert s.query(m.Item).filter_by(job_id=jid).count() == 5                    # статистика и результаты сохранены
        assert s.query(m.FileRec).one().server_name == "w1"                          # запись о скачанном файле сохранена
        alerts = alertsvc.open_alerts(s)
        assert [a.error_code for a in alerts] == ["job_stalled"]                      # алерт воркера закрыт, алерт задания не тронут
        assert s.query(m.AuditLog).filter_by(action="server.delete").count() == 1
        assert s.query(m.Event).filter_by(op="server.delete").count() == 1
        assert s.query(m.Event).filter_by(op="lease.released").count() == 1

        # удаление последнего сервера с активной арендой переводит pausing-задание в paused
        jobsvc.get_job(s, jid, lock=True)
        w2 = s.get(m.Worker, w2_id)
        ch.status, ch.leased_by = "leased", w2.id
        ch.lease_expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        jobsvc.pause(s, jid)
        assert s.get(m.Job, jid).state == "pausing"
        from lc_coordinator.services import workers as wsvc
        wsvc.delete_worker(s, w2.id, user=SimpleNamespace(id=1, username="admin"), ip="127.0.0.1")
        s.commit()
        assert s.get(m.Job, jid).state == "paused"
