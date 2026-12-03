"""Управление пользователями через вкладку /users: создание, смена роли, сброс пароля, удаление и защита от блокировки."""
import re
from urllib.parse import unquote

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from tests.integration.test_web import csrf_of, login_form


def form(client, url, data=None, referer="https://testserver/users"):
    return client.post(url, data={"_csrf": csrf_of(client), **(data or {})}, headers={"Referer": referer})


def test_users_tab_visibility_and_role_gating(lc_app):
    cv, _ = login_form(lc_app, "viewer")
    co, _ = login_form(lc_app, "operator")
    ca, _ = login_form(lc_app, "administrator")

    for c in (cv, co):
        assert c.get("/users").status_code == 403
        assert 'href="/users"' not in c.get("/").text and 'href="/users"' not in c.get("/more").text
        assert c.post("/ui/users/create", json={"username": "u1", "role": "viewer", "password": "Password123"},
                      headers={"X-CSRF-Token": csrf_of(c)}).status_code == 403

    assert 'href="/users"' in ca.get("/").text and 'href="/users"' in ca.get("/more").text
    assert 'href="/users"' in ca.get("/system").text and 'href="/system"' in ca.get("/users").text
    assert ca.post("/ui/users/create", json={"username": "u1", "role": "viewer", "password": "Password123"}).status_code == 403


def test_create_role_change_password_reset_and_delete_user_lifecycle(lc_app, engine):
    ca, _ = login_form(lc_app, "administrator")

    # 1. добавление пользователя с выбором уровня доступа (без утечки пароля в БД/журнал/адрес)
    r = form(ca, "/ui/users/create", {"username": "teacher", "role": "viewer", "password": "InitPassword1"})
    assert r.status_code == 303 and "fok=1" in r.headers["location"] and "InitPassword1" not in r.headers["location"]

    # дубль имени отклоняется с читаемой ошибкой
    dup = form(ca, "/ui/users/create", {"username": "teacher", "role": "operator", "password": "InitPassword1"})
    assert dup.status_code == 303 and "fok=0" in dup.headers["location"] and "уже существует" in unquote(dup.headers["location"])

    # новый пользователь входит с выданным паролем и имеет права viewer
    ct = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert ct.post("/login", data={"username": "teacher", "password": "InitPassword1"}).status_code == 303
    assert ct.get("/").status_code == 200 and ct.get("/jobs").status_code == 200 and ct.get("/users").status_code == 403
    assert "Создать задание" not in ct.get("/jobs").text

    with Session(engine) as s:
        tid = s.query(m.User).filter_by(username="teacher").one().id
        aid = s.query(m.User).filter_by(username="administrator").one().id

    # 2. повышение и понижение уровня доступа применяются немедленно на текущей сессии
    up = form(ca, f"/ui/users/{tid}/role", {"role": "administrator"})
    assert up.status_code == 303 and "fok=1" in up.headers["location"]
    assert ct.get("/users").status_code == 200

    down = form(ca, f"/ui/users/{tid}/role", {"role": "operator"})
    assert down.status_code == 303 and "fok=1" in down.headers["location"]
    assert ct.get("/users").status_code == 403 and "Создать задание" in ct.get("/jobs").text
    with Session(engine) as s:
        assert s.query(m.UserRole).filter_by(user_id=tid).count() == 1          # старая роль заменена, а не продублирована

    # 3. ручной и автоматический сброс пароля
    rp = form(ca, f"/ui/users/{tid}/reset-password", {"password": "ManualReset99"})
    assert rp.status_code == 303 and "fok=1" in rp.headers["location"]
    c2 = TestClient(lc_app, base_url="https://testserver", follow_redirects=False)
    assert c2.post("/login", data={"username": "teacher", "password": "InitPassword1"}).headers["location"] == "/login?error=1"
    assert c2.post("/login", data={"username": "teacher", "password": "ManualReset99"}).headers["location"] == "/"

    auto = form(ca, f"/ui/users/{tid}/reset-password", {"password": ""})
    assert auto.status_code == 200 and "no-store" in auto.headers["cache-control"] and "<script" not in auto.text.lower()
    m_pw = re.search(r'<pre class="mono card">([^<]+)</pre>', auto.text)
    assert m_pw is not None and len(m_pw.group(1)) >= 8
    gen_pw = m_pw.group(1)
    assert c2.post("/login", data={"username": "teacher", "password": "ManualReset99"}).headers["location"] == "/login?error=1"
    assert c2.post("/login", data={"username": "teacher", "password": gen_pw}).headers["location"] == "/"

    # 4. защита от самоблокировки и удаления/понижения последнего администратора
    assert ca.post(f"/ui/users/{aid}/delete", headers={"X-CSRF-Token": csrf_of(ca)}).status_code == 409
    assert ca.post(f"/ui/users/{aid}/role", json={"role": "viewer"}, headers={"X-CSRF-Token": csrf_of(ca)}).status_code == 409

    # 5. удаление пользователя через страницу подтверждения сразу закрывает его сессию
    page = ca.get("/users").text
    row_html = page.split("<strong>teacher</strong>", 1)[1].split("</tr>", 1)[0]
    link = re.search(r'<a class="btn danger" href="(/confirm\?[^"]+)"[^>]*>Удалить</a>', row_html)
    assert link is not None
    ask = ca.get(link.group(1).replace("&amp;", "&"))
    assert ask.status_code == 200 and "Вы уверены?" in ask.text and f'action="/ui/users/{tid}/delete"' in ask.text
    deleted = form(ca, f"/ui/users/{tid}/delete")
    assert deleted.status_code == 303 and "fok=1" in deleted.headers["location"]
    assert ct.get("/").status_code == 303 and ct.get("/").headers["location"] == "/login"

    with Session(engine) as s:
        assert s.get(m.User, tid) is None and s.query(m.UserRole).filter_by(user_id=tid).count() == 0
        actions = [a.action for a in s.query(m.AuditLog).filter(m.AuditLog.action.like("user.%")).order_by(m.AuditLog.id)]
        assert actions == ["user.create", "user.role", "user.role", "user.reset_password", "user.reset_password", "user.delete"]
        dump = " ".join(str((a.action, a.details)) for a in s.query(m.AuditLog)) + " ".join(e.message for e in s.query(m.Event))
        assert "InitPassword1" not in dump and "ManualReset99" not in dump and gen_pw not in dump
