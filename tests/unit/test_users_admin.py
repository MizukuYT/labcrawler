"""Юнит-тесты валидации и шаблонов управления пользователями (работают без БД)."""
from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request

from lc_coordinator.security import Role
from lc_coordinator.services import users as usersvc
from lc_coordinator.web import views


def _req(path: str = "/users") -> Request:
    app = SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(session_secret="unit-test-secret"),
        sessions=SimpleNamespace(read=lambda _: {"csrf": "csrf-u"}),
    ))
    return Request({
        "type": "http", "method": "GET", "path": path, "query_string": b"",
        "headers": [(b"host", b"testserver")], "app": app, "scheme": "https", "server": ("testserver", 443),
    })


def test_validate_username_role_and_password():
    assert usersvc.validate_username("  teacher_1.lab ") == "teacher_1.lab"
    assert usersvc.validate_role(" operator ") == Role.operator
    assert usersvc.validate_password("StrongPass1") == "StrongPass1"

    for bad_name in ("a", "bad user", "<script>", "user\nname"):
        with pytest.raises(HTTPException) as e:
            usersvc.validate_username(bad_name)
        assert e.value.status_code == 422

    for bad_role in ("", "superuser", "admin"):
        with pytest.raises(HTTPException) as e:
            usersvc.validate_role(bad_role)
        assert e.value.status_code == 422

    for bad_pw in ("", "short", "1234567", "        ", "abc\ndef123", "x" * 129):
        with pytest.raises(HTTPException) as e:
            usersvc.validate_password(bad_pw)
        assert e.value.status_code == 422


def test_users_templates_respect_roles_nojs_and_escaping():
    xss = "<script>alert(1)</script>"
    rows = [
        {"id": 1, "username": "administrator", "role": "administrator", "role_title": "администратор", "created_at": None},
        {"id": 2, "username": xss, "role": "viewer", "role_title": "наблюдатель", "created_at": None},
    ]
    ctx = {
        **views.base_ctx(_req("/users"), SimpleNamespace(id=1, username="administrator", role=Role.administrator)),
        "request": _req("/users"), "page": "users", "tab": "users",
        "users": rows, "roles": usersvc.ROLE_INFO,
    }
    html = views.templates.get_template("users.html").render(ctx)
    assert xss not in html and "&lt;script&gt;" in html
    assert "<script" not in html.lower() and "onclick=" not in html.lower() and 'style="' not in html.lower()
    assert 'href="/system"' in html and 'href="/users"' in html
    assert 'action="/ui/users/create"' in html and 'action="/ui/users/2/role"' in html and 'action="/ui/users/2/reset-password"' in html
    assert re.search(r'<a class="btn danger" href="/confirm\?[^"]+"[^>]*>Удалить</a>', html)

    # для наблюдателя вкладка «Пользователи» в меню «Ещё» скрыта
    more_v = views.templates.get_template("more.html").render({
        **views.base_ctx(_req("/more"), SimpleNamespace(id=9, username="v", role=Role.viewer)),
        "request": _req("/more"), "page": "more",
    })
    assert 'href="/users"' not in more_v

    pw_html = views.templates.get_template("user_password.html").render({
        **views.base_ctx(_req("/users"), SimpleNamespace(id=1, username="administrator", role=Role.administrator)),
        "request": _req("/users"), "page": "users", "tab": "users", "target_name": xss, "generated": "TempPass99",
    })
    assert xss not in pw_html and "TempPass99" in pw_html and "<script" not in pw_html.lower()
