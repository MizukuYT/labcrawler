from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.db import get_session
from lc_coordinator.security import (
    SESSION_COOKIE, CurrentUser, require_role, Role, user_role, verify_password,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginReq(BaseModel):
    username: str
    password: str


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/login")
def login(req: LoginReq, request: Request, response: Response, s: Session = Depends(get_session)):
    st = request.app.state
    ip = client_ip(request)
    if st.login_limiter.blocked(ip):
        raise HTTPException(429, "слишком много попыток входа, повторите позже", headers={"Retry-After": "60"})
    u = s.scalars(select(m.User).where(m.User.username == req.username)).first()
    ok = bool(u and u.is_active and verify_password(req.password, u.password_hash))
    role = user_role(s, u.id) if ok and u else None
    if not ok or role is None:
        st.login_limiter.fail(ip)
        s.add(m.AuditLog(actor=req.username[:64], action="login_failed", ip=ip))
        s.commit()
        raise HTTPException(401, "неверное имя пользователя или пароль")
    st.login_limiter.reset(ip)
    cookie, csrf = st.sessions.issue(u.id)
    response.set_cookie(
        SESSION_COOKIE, cookie, httponly=True, secure=st.settings.secure_cookies,
        samesite="strict", max_age=st.settings.session_ttl_s, path="/",
    )
    s.add(m.AuditLog(user_id=u.id, actor=u.username, action="login", ip=ip))
    return {"username": u.username, "role": role.name, "csrf_token": csrf}


@router.post("/logout")
def logout(response: Response, user: CurrentUser = Depends(require_role(Role.viewer)),
           s: Session = Depends(get_session)):
    s.add(m.AuditLog(user_id=user.id, actor=user.username, action="logout"))
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: CurrentUser = Depends(require_role(Role.viewer))):
    return {"username": user.username, "role": user.role.name}
