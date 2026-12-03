"""Управление пользователями, ролями и паролями (разделы 11, 14)."""
from __future__ import annotations

import re
import secrets as pysecrets

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.security import Role, create_user, ensure_roles, hash_password, user_role
from lc_coordinator.services.audit import audit, emit_event

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128

ROLE_INFO: tuple[tuple[str, str, str], ...] = (
    ("viewer", "наблюдатель", "просмотр панели, серверов, библиотеки и результатов"),
    ("operator", "оператор", "создание и управление заданиями + все права наблюдателя"),
    ("administrator", "администратор", "серверы, SSH, система и пользователи + все права"),
)
ROLE_TITLES = {k: title for k, title, _ in ROLE_INFO}


def validate_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.fullmatch(name):
        raise HTTPException(422, "Имя пользователя: 2–64 символа (латиница, цифры, точка, дефис, подчёркивание).")
    return name


def validate_role(role_name: str) -> Role:
    key = (role_name or "").strip()
    if key not in Role.__members__:
        raise HTTPException(422, "Роль должна быть viewer, operator или administrator.")
    return Role[key]


def validate_password(password: str) -> str:
    if "\n" in password or "\r" in password or not password.strip():
        raise HTTPException(422, "Пароль не должен быть пустым или содержать перенос строки.")
    if not (MIN_PASSWORD_LEN <= len(password) <= MAX_PASSWORD_LEN):
        raise HTTPException(422, f"Пароль должен содержать от {MIN_PASSWORD_LEN} до {MAX_PASSWORD_LEN} символов.")
    return password


def _other_admins_count(s: Session, exclude_id: int) -> int:
    rows = s.scalars(
        select(m.User.id)
        .join(m.UserRole, m.UserRole.user_id == m.User.id)
        .join(m.Role, m.Role.id == m.UserRole.role_id)
        .where(m.Role.name == Role.administrator.name, m.User.is_active.is_(True), m.User.id != exclude_id)
        .with_for_update(of=m.User)
    ).all()
    return len(rows)


def list_users(s: Session) -> list[dict]:
    out = []
    for u in s.scalars(select(m.User).order_by(m.User.username)):
        r = user_role(s, u.id)
        rname = r.name if r else ""
        out.append({
            "id": u.id, "username": u.username, "is_active": u.is_active, "created_at": u.created_at,
            "role": rname, "role_title": ROLE_TITLES.get(rname, "без роли"),
        })
    return out


def create_account(s: Session, *, username: str, password: str, role_name: str, actor, ip: str | None = None) -> m.User:
    name = validate_username(username)
    role = validate_role(role_name)
    pw = validate_password(password)
    if s.scalars(select(m.User).where(m.User.username == name)).first() is not None:
        raise HTTPException(409, f"пользователь {name} уже существует")
    u = create_user(s, name, pw, role)
    audit(s, user=actor, action="user.create", target_type="user", target_id=name, ip=ip,
          details={"username": name, "role": role.name})
    emit_event(s, op="user.create", result="ok", message=f"создан пользователь {name} ({role.name})")
    return u


def change_role(s: Session, user_id: int, role_name: str, *, actor, ip: str | None = None) -> dict:
    new_role = validate_role(role_name)
    u = s.scalars(select(m.User).where(m.User.id == user_id).with_for_update()).first()
    if u is None:
        raise HTTPException(404, "пользователь не найден")
    old_role = user_role(s, u.id)
    if actor is not None and u.id == actor.id and new_role != Role.administrator:
        raise HTTPException(409, "нельзя понизить собственную учётную запись администратора")
    if old_role == Role.administrator and new_role != Role.administrator and _other_admins_count(s, u.id) == 0:
        raise HTTPException(409, "нельзя забрать права у последнего администратора")
    roles = ensure_roles(s)
    s.execute(delete(m.UserRole).where(m.UserRole.user_id == u.id))
    s.add(m.UserRole(user_id=u.id, role_id=roles[new_role.name]))
    s.flush()
    details = {"username": u.username, "from": old_role.name if old_role else None, "to": new_role.name}
    audit(s, user=actor, action="user.role", target_type="user", target_id=u.username, ip=ip, details=details)
    emit_event(s, op="user.role", result="ok",
               message=f"роль пользователя {u.username}: {details['from'] or '—'} -> {new_role.name}")
    return details


def reset_password(s: Session, user_id: int, new_password: str = "", *, actor, ip: str | None = None) -> tuple[m.User, str | None]:
    u = s.scalars(select(m.User).where(m.User.id == user_id).with_for_update()).first()
    if u is None:
        raise HTTPException(404, "пользователь не найден")
    generated: str | None = None
    if new_password == "":
        generated = pysecrets.token_urlsafe(10)
        pw = generated
    else:
        pw = validate_password(new_password)
    u.password_hash = hash_password(pw)
    s.flush()
    audit(s, user=actor, action="user.reset_password", target_type="user", target_id=u.username, ip=ip,
          details={"username": u.username, "mode": "generated" if generated else "manual"})
    emit_event(s, op="user.reset_password", result="ok", message=f"сброшен пароль пользователя {u.username}")
    return u, generated


def delete_account(s: Session, user_id: int, *, actor, ip: str | None = None) -> dict:
    u = s.scalars(select(m.User).where(m.User.id == user_id).with_for_update()).first()
    if u is None:
        raise HTTPException(404, "пользователь не найден")
    if actor is not None and u.id == actor.id:
        raise HTTPException(409, "нельзя удалить собственную учётную запись")
    old_role = user_role(s, u.id)
    if old_role == Role.administrator and _other_admins_count(s, u.id) == 0:
        raise HTTPException(409, "нельзя удалить последнего администратора")
    name = u.username
    s.execute(delete(m.UserRole).where(m.UserRole.user_id == u.id))
    s.execute(delete(m.UserQuota).where(m.UserQuota.user_id == u.id))
    s.delete(u)
    s.flush()
    details = {"username": name, "role": old_role.name if old_role else None}
    audit(s, user=actor, action="user.delete", target_type="user", target_id=name, ip=ip, details=details)
    emit_event(s, op="user.delete", result="deleted", message=f"пользователь {name} удалён")
    return details
