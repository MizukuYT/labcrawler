"""Веб-интерфейс координатора (раздел 11): серверные страницы + фрагменты, обновляемые раз в 3 с."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from lc_common.states import ItemStatus, JobState
from lc_coordinator import models as m
from lc_coordinator.config import JobConfig, ServerCfg
from lc_coordinator.db import get_session
from lc_coordinator.security import (
    CSRF_HEADER, SESSION_COOKIE, CurrentUser, Role, current_user_optional, user_role, verify_password,
)
from lc_coordinator.services import jobs as svc
from lc_coordinator.services import library as libsvc
from lc_coordinator.services import users as usersvc
from lc_coordinator.services import viewmodels as vm
from lc_coordinator.services import workers as wsvc
from lc_coordinator.services.audit import audit
from lc_coordinator.web import sshconsole as sshc

BASE = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE / "templates"))
router = APIRouter(include_in_schema=False)

CSP = ("default-src 'self'; script-src 'none'; style-src 'self'; img-src 'self' data:; connect-src 'self'; media-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
CSP_SSH = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; media-src 'self'; "
           "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


# ----------------------------------------------------------------- фильтры форматирования

def bytes_h(v: Any) -> str:
    if v is None:
        return "—"
    v = float(v)
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if abs(v) < 1024 or unit == "ТБ":
            return f"{v:.0f} {unit}" if unit == "Б" else f"{v:.1f} {unit}"
        v /= 1024
    return "—"


def rate_h(v: Any) -> str:
    return "—" if v is None else bytes_h(v) + "/с"


def dur_h(sec: Any) -> str:
    if sec is None:
        return "—"
    sec = int(sec)
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    mi, s = divmod(r, 60)
    return (f"{d}д " if d else "") + (f"{h}ч " if h or d else "") + (f"{mi}м " if mi or h or d else "") + f"{s}с"


def ago_h(sec: Any) -> str:
    return "—" if sec is None else (f"{int(sec)} с назад" if sec < 120 else dur_h(sec) + " назад")


def num_h(v: Any, nd: int = 0) -> str:
    if v is None:
        return "—"
    return f"{v:,.{nd}f}".replace(",", " ")


def dt_h(v: Any) -> str:
    return "—" if not v else v.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def clock_h(sec: Any) -> str:
    """Длительность как у видеоплеера: 4:07 или 1:02:33."""
    if sec is None:
        return ""
    h, r = divmod(int(sec), 3600)
    mi, s = divmod(r, 60)
    return f"{h}:{mi:02d}:{s:02d}" if h else f"{mi}:{s:02d}"


from lc_coordinator.web.labels import reason, ru  # noqa: E402

for _n, _f in dict(bytes_h=bytes_h, rate_h=rate_h, dur_h=dur_h, ago_h=ago_h, num_h=num_h, dt_h=dt_h, clock_h=clock_h, ru=ru,
                   reason=reason).items():
    templates.env.filters[_n] = _f



# ----------------------------------------------------------------- разбор параметров форм (пустое поле = не задано)

def opt_int(v: str | None, name: str) -> int | None:
    if v is None or v.strip() == "":
        return None
    try:
        return int(v)
    except ValueError:
        raise HTTPException(422, f"параметр {name} должен быть целым числом") from None


def opt_uuid(v: str | None, name: str) -> uuid.UUID | None:
    if v is None or v.strip() == "":
        return None
    try:
        return uuid.UUID(v)
    except ValueError:
        raise HTTPException(422, f"параметр {name} должен быть UUID") from None


def opt_dt(v: str | None, name: str) -> datetime | None:
    if v is None or v.strip() == "":
        return None
    try:
        d = datetime.fromisoformat(v)
    except ValueError:
        raise HTTPException(422, f"параметр {name}: неверная дата/время") from None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

# ----------------------------------------------------------------- авторизация страниц

class LoginRedirect(Exception):
    pass


def web_user(user: CurrentUser | None = Depends(current_user_optional)) -> CurrentUser:
    if user is None:
        raise LoginRedirect()
    return user


def need(min_role: Role):
    def dep(user: CurrentUser = Depends(web_user)) -> CurrentUser:
        if user.role < min_role:
            raise HTTPException(403, f"нужна роль {min_role.name}")
        return user
    return dep


THEMES = ("light", "dark", "sakura")


def base_ctx(request: Request, user: CurrentUser | None) -> dict:
    """Что нужно каждой странице: токен CSRF для форм, выбранная тема (cookie), сообщение после действия (?flash=)."""
    data = request.app.state.sessions.read(request.cookies.get(SESSION_COOKIE)) or {}
    theme = request.cookies.get("lc-theme")
    q = request.query_params
    return {"user": user, "csrf": data.get("csrf", ""), "Role": Role, "now": datetime.now(timezone.utc),
            "theme": theme if theme in THEMES else None, "flash": (q.get("flash") or "").strip()[:400] or None,
            "flash_ok": q.get("fok") != "0"}


CONFIRM_MAX_AGE_S = 600


def _confirm_sig(request: Request, payload: str) -> str:
    key = request.app.state.settings.session_secret.encode()
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()[:32]


def confirm_url(request: Request, action: str, text: str, yes: str = "Да, выполнить", fields: dict | None = None) -> str:
    """Ссылка на страницу «Вы уверены?». Действие, текст и поля подписаны: подменить их в адресе нельзя."""
    back = request.url.path + (("?" + request.url.query) if request.url.query else "")
    body = json.dumps({"a": action, "t": text, "y": yes, "f": {k: str(v) for k, v in (fields or {}).items()}, "b": back,
                       "e": int(time.time()) + CONFIRM_MAX_AGE_S}, ensure_ascii=False, separators=(",", ":"))
    payload = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"/confirm?p={payload}&s={_confirm_sig(request, payload)}"


templates.env.globals["confirm_url"] = confirm_url


def _static_version() -> int:
    """Версия статики для ?v=…: меняется при правке CSS/JS, поэтому браузер не держит старую копию."""
    try:
        mtimes = [int((BASE / "static" / n).stat().st_mtime) for n in ("app.css", "ssh.js") if (BASE / "static" / n).exists()]
        return max(mtimes) if mtimes else 0
    except OSError:
        return 0


templates.env.globals["static_v"] = _static_version()
templates.env.filters["tilde"] = sshc.tilde


def live_ctx(request: Request, path: str, live: str | None, interval: int = 4) -> dict:
    """Автообновление страницы (meta refresh) и ссылка, которая его выключает/включает (чтобы спокойно прочитать и открыть блоки)."""
    q = "&" if "?" in path else "?"
    if live == "0":
        return {"refresh": None, "live_link": (path, "▶ Включить автообновление")}
    return {"refresh": interval, "refresh_url": path, "live_link": (f"{path}{q}live=0", "⏸ Не обновлять страницу")}


def frag(request: Request, name: str, user: CurrentUser | None, **ctx) -> Markup:
    """Фрагмент страницы (панель, карточки серверов…), встроенный в саму страницу: обновляется перезагрузкой, без скриптов."""
    return Markup(templates.get_template(name).render({"request": request, **base_ctx(request, user), **ctx}))


def render(request: Request, name: str, user: CurrentUser | None, **ctx) -> HTMLResponse:
    resp = templates.TemplateResponse(request, name, {**base_ctx(request, user), **ctx})
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    return resp


def pick_job(s: Session, job_id: int | None) -> m.Job | None:
    if job_id is not None:
        return s.get(m.Job, job_id)
    running = s.scalars(select(m.Job).where(m.Job.state.in_(("running", "pausing", "paused", "stopping")))
                        .order_by(m.Job.id.desc())).first()
    return running or s.scalars(select(m.Job).order_by(m.Job.id.desc())).first()


def jobs_list(s: Session) -> list[m.Job]:
    return list(s.scalars(select(m.Job).order_by(m.Job.id.desc()).limit(50)))


# ----------------------------------------------------------------- вход / выход

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, error: str | None = None):
    return render(request, "login.html", None, error=error)


@router.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...),
                 s: Session = Depends(get_session)):
    st = request.app.state
    ip = request.client.host if request.client else "unknown"
    if st.login_limiter.blocked(ip):
        resp = render(request, "login.html", None, error="Слишком много попыток входа, повторите через минуту")
        resp.status_code = 429
        resp.headers["Retry-After"] = "60"
        return resp
    u = s.scalars(select(m.User).where(m.User.username == username)).first()
    ok = bool(u and u.is_active and verify_password(password, u.password_hash))
    role = user_role(s, u.id) if ok and u else None
    if not ok or role is None:
        st.login_limiter.fail(ip)
        audit(s, user=None, actor=username[:64], action="login_failed", ip=ip)
        s.commit()
        return RedirectResponse("/login?error=1", status_code=303)
    st.login_limiter.reset(ip)
    cookie, _ = st.sessions.issue(u.id)
    audit(s, user=u, action="login", ip=ip)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(SESSION_COOKIE, cookie, httponly=True, secure=st.settings.secure_cookies, samesite="strict",
                    max_age=st.settings.session_ttl_s, path="/")
    return resp


@router.get("/more", response_class=HTMLResponse)
def more_page(request: Request, user: CurrentUser = Depends(web_user)):
    return render(request, "more.html", user, page="more")


@router.get("/confirm", response_class=HTMLResponse)
def confirm_page(request: Request, p: str = "", s: str = "", user: CurrentUser = Depends(web_user)):
    """Страница «Вы уверены?»: без автообновления, поэтому окно не исчезает, пока читаете."""
    try:
        if not hmac.compare_digest(s, _confirm_sig(request, p)):
            raise ValueError("подпись")
        d = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)).decode())
        if d["e"] < time.time():
            raise ValueError("срок")
        action = str(d["a"])
        if not action.startswith("/ui/") or ".." in action:
            raise ValueError("адрес")
    except (ValueError, KeyError, TypeError):
        return render(request, "confirm.html", user, bad=True, page="")
    back = d["b"] if str(d["b"]).startswith("/") and not str(d["b"]).startswith("//") else "/"
    return render(request, "confirm.html", user, bad=False, page="", action=action, text=d["t"], yes=d["y"],
                  fields=d["f"], back=back)


@router.post("/theme")
async def set_theme(request: Request):
    """Выбор темы оформления: запоминается cookie, доступен и до входа (настройка внешнего вида, а не действие над данными)."""
    from lc_coordinator.web.formbridge import safe_back

    form = await request.form()
    choice = str(form.get("theme", ""))
    resp = RedirectResponse(safe_back(request.headers.get("referer"), request.headers.get("host")), status_code=303)
    if choice in THEMES:
        resp.set_cookie("lc-theme", choice, max_age=365 * 24 * 3600, path="/", samesite="lax",
                        secure=request.url.scheme == "https")
    elif choice == "auto":
        resp.delete_cookie("lc-theme", path="/")
    return resp


@router.post("/logout")
def logout(request: Request, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    audit(s, user=user, action="logout", ip=request.client.host if request.client else None)
    resp = JSONResponse({"ok": True, "redirect": "/login"})
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


# ----------------------------------------------------------------- панель

@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request, job: str | None = None, live: str | None = None, user: CurrentUser = Depends(web_user),
              s: Session = Depends(get_session)):
    j = pick_job(s, opt_int(job, "job"))
    body = (frag(request, "f_dashboard.html", user, d=vm.dashboard_vm(s, j)) if j is not None else
            frag(request, "f_empty.html", user, text="Заданий пока нет. Создайте первое на странице «Задания»."))
    return render(request, "dashboard.html", user, job=j, jobs=jobs_list(s), page="dashboard", frag=body,
                  **live_ctx(request, "/" + (f"?job={j.id}" if j is not None else ""), live))


@router.get("/ui/f/dashboard", response_class=HTMLResponse)
def f_dashboard(request: Request, job: str | None = None, user: CurrentUser = Depends(web_user),
                s: Session = Depends(get_session)):
    j = pick_job(s, opt_int(job, "job"))
    if j is None:
        return render(request, "f_empty.html", user, text="Заданий пока нет. Создайте первое на странице «Задания».")
    return render(request, "f_dashboard.html", user, d=vm.dashboard_vm(s, j))


# ----------------------------------------------------------------- серверы

@router.get("/workers", response_class=HTMLResponse)
def workers_page(request: Request, live: str | None = None, open: str | None = None, user: CurrentUser = Depends(web_user),
                 s: Session = Depends(get_session)):
    """Карточки серверов компактные; полные показатели раскрываются ссылкой «Подробнее» (?open=<id>) или «Развернуть все» (?open=all).
    Раскрытие хранится в адресе, поэтому автообновление страницы его не сбрасывает."""
    ws = vm.workers_vm(s, None)
    opened = {x for x in (open or "").split(",") if x}
    body = frag(request, "f_workers.html", user, workers=ws, open_all="all" in opened, open_ids=opened, toggle=True)
    summary = {"total": len(ws), "online": sum(1 for w in ws if w["status"] == "online"),
               "downloads": sum(w["active_downloads"] for w in ws if w["status"] == "online"),
               "speed": sum(w["download_bps"] or 0 for w in ws if w["status"] == "online")}
    path = "/workers" + (f"?open={quote(','.join(sorted(opened)), safe=',')}" if opened else "")
    return render(request, "workers.html", user, page="workers", frag=body, servers=ws, summary=summary, tab="overview",
                  all_open="all" in opened, **live_ctx(request, path, live))


@router.get("/workers/new", response_class=HTMLResponse)
def worker_new_page(request: Request, user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    servers = [{"id": str(x.id), "name": x.name, "host": x.host, "status": x.status}
               for x in s.scalars(select(m.Worker).order_by(m.Worker.name))]
    st = request.app.state.settings
    return render(request, "worker_new.html", user, page="workers", tab="overview",
                  ts_default=st.coordinator_ts_ip or "", has_default_ts=bool(st.tailscale_authkey), servers=servers)


@router.get("/ui/f/workers", response_class=HTMLResponse)
def f_workers(request: Request, job: str | None = None, user: CurrentUser = Depends(web_user),
              s: Session = Depends(get_session)):
    return render(request, "f_workers.html", user, workers=vm.workers_vm(s, opt_int(job, "job")))


@router.get("/workers/{worker_id}", response_class=HTMLResponse)
def worker_page(request: Request, worker_id: uuid.UUID, live: str | None = None, user: CurrentUser = Depends(web_user),
                s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    body = frag(request, "f_worker.html", user, v=vm.worker_vm(s, w, vm.db_now(s)), hist=vm.worker_history(s, w.id))
    return render(request, "worker.html", user, w=w, page="workers", frag=body, **live_ctx(request, f"/workers/{w.id}", live))


@router.get("/ui/f/worker/{worker_id}", response_class=HTMLResponse)
def f_worker(request: Request, worker_id: uuid.UUID, user: CurrentUser = Depends(web_user),
             s: Session = Depends(get_session)):
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    now = vm.db_now(s)
    return render(request, "f_worker.html", user, v=vm.worker_vm(s, w, now), hist=vm.worker_history(s, w.id))


SSH_RUN_TIMEOUT_S = 30
SSH_OUTPUT_MAX = 20000


def _ssh_target(w: m.Worker):
    from lc_coordinator.ssh.gateway import target_for_worker

    return target_for_worker(w)


def _ssh_wants_json(request: Request) -> bool:
    return request.headers.get("x-requested-with", "").lower() == "fetch"


def _ssh_json(request: Request, st: dict | None, *, error: str | None = None, status: int = 200) -> JSONResponse:
    if st is None:
        return JSONResponse({"ok": False, "connected": False, "error": error or "Сеанс не найден"},
                            status_code=status if status >= 400 else 200, headers={"Cache-Control": "no-store"})
    settings = request.app.state.settings
    home = st.get("home") or ""
    cwd = st["cwd"]
    cwd_tilde = sshc.tilde(cwd, home)
    hist = [{"cwd_tilde": sshc.tilde(h["cwd"], home), "cmd": h["cmd"],
             "out": h.get("out") or "", "bad": bool(h.get("bad"))} for h in st["h"]]
    used = sorted({h["cmd"] for h in st["h"] if h.get("cmd")})[-30:]
    return JSONResponse({
        "ok": error is None,
        "connected": True,
        "state": sshc.pack(settings.session_secret, st),
        "ident": st["id"],
        "cwd": cwd,
        "cwd_tilde": cwd_tilde,
        "ttl": f"{st['id']}: {cwd_tilde}",
        "hist": hist,
        "used": used,
        "error": error,
    }, status_code=status, headers={"Cache-Control": "no-store"})


def _ssh_page(request: Request, user: CurrentUser, s: Session, w: m.Worker | None, st: dict | None = None, *,
              error: str | None = None, notice: str | None = None, status: int = 200) -> HTMLResponse:
    """Страница консоли: список серверов для выпадающего списка и (если есть сеанс) подписанное состояние для формы."""
    settings = request.app.state.settings
    servers = [{"id": str(x.id), "name": x.name, "host": x.host} for x in s.scalars(select(m.Worker).order_by(m.Worker.name))]
    ctx: dict[str, Any] = dict(w=w, servers=servers, page="workers", tab="ssh", error=error, notice=notice, quick=sshc.QUICK,
                               run_timeout=SSH_RUN_TIMEOUT_S, idle_min=round(settings.ssh_idle_s / 60), connected=st is not None,
                               max_min=round(settings.ssh_max_session_s / 60))
    if st is not None:
        ctx.update(state=sshc.pack(settings.session_secret, st), hist=st["h"], cwd=st["cwd"], home=st.get("home") or "", ident=st["id"],
                   system=st["sys"], used=sorted({h["cmd"] for h in st["h"] if h.get("cmd")})[-30:])
    resp = render(request, "ssh.html", user, **ctx)
    resp.status_code = status
    resp.headers["Content-Security-Policy"] = CSP_SSH
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _ssh_worker(s: Session, worker_id: uuid.UUID) -> m.Worker:
    w = s.get(m.Worker, worker_id)
    if not w:
        raise HTTPException(404, "сервер не найден")
    return w


def _ssh_state(request: Request, user: CurrentUser, w: m.Worker, token: str) -> tuple[dict | None, str | None, dict | None]:
    """(действующее состояние, причина отказа, расшифрованное состояние). Подпись, пользователь и сервер проверяются."""
    settings = request.app.state.settings
    raw = sshc.unpack(settings.session_secret, token)
    st, why = sshc.check_state(raw, uid=user.id, worker=str(w.id), max_session_s=settings.ssh_max_session_s,
                               idle_s=settings.ssh_idle_s)
    return st, why, raw


def _ssh_pool(request: Request) -> sshc.ConnPool:
    """Пул открытых соединений консоли этого координатора (заодно закрывает простаивающие)."""
    st = request.app.state
    pool = getattr(st, "ssh_pool", None)
    if pool is None:
        pool = st.ssh_pool = sshc.ConnPool()
    pool.sweep(st.settings.ssh_idle_s)
    return pool


def _ssh_close_audit(s: Session, user: CurrentUser, w: m.Worker, raw: dict | None, reason: str, ip: str | None,
                     request: Request | None = None) -> None:
    if request is not None and raw and raw.get("sid"):
        _ssh_pool(request).drop(str(raw["sid"]))
    if raw and raw.get("u") == user.id and raw.get("w") == str(w.id):
        audit(s, user=user, action="ssh.close", target_type="worker", target_id=w.id, ip=ip,
              details={"session": str(raw.get("sid", ""))[:16], "reason": reason,
                       "duration_s": round(max(0.0, time.time() - float(raw.get("t0", time.time()))), 1)})
        s.commit()


@router.get("/ssh", response_class=HTMLResponse)
def ssh_index(request: Request, w: str | None = None, user: CurrentUser = Depends(need(Role.administrator)),
              s: Session = Depends(get_session)):
    """Консоль SSH: выбор сервера в выпадающем списке. Страница сама ни к одному серверу не подключается."""
    wid = opt_uuid(w, "w")
    if wid is not None:
        return RedirectResponse(f"/ssh/{wid}", status_code=303)
    return _ssh_page(request, user, s, None)


@router.get("/ssh/{worker_id}", response_class=HTMLResponse)
def ssh_page(request: Request, worker_id: uuid.UUID, user: CurrentUser = Depends(need(Role.administrator)),
             s: Session = Depends(get_session)):
    return _ssh_page(request, user, s, _ssh_worker(s, worker_id))


class SshConnectReq(BaseModel):
    worker: str = ""


async def _ssh_connect(request: Request, user: CurrentUser, s: Session, w: m.Worker) -> HTMLResponse:
    import asyncio

    from lc_coordinator.ssh.gateway import GatewayError

    ip, sid = _ip(request), uuid.uuid4().hex[:12]
    settings = request.app.state.settings
    try:
        conn = await request.app.state.ssh_connector.connect(_ssh_target(w))
        try:
            r = await asyncio.wait_for(conn.run(sshc.PROBE, check=False), timeout=SSH_RUN_TIMEOUT_S)
        except BaseException:
            conn.close()
            raise
        _ssh_pool(request).put(sid, conn)          # соединение остаётся открытым: первая команда выполнится сразу
    except (GatewayError, asyncio.TimeoutError) as e:
        why = str(e) if isinstance(e, GatewayError) else f"сервер не ответил за {SSH_RUN_TIMEOUT_S} с"
        audit(s, user=user, action="ssh.open_failed", target_type="worker", target_id=w.id, ip=ip,
              details={"session": sid, "error": why[:200]})
        s.commit()
        return _ssh_page(request, user, s, w, error=f"Не удалось подключиться к {w.name}: {why}", status=502)
    ident, cwd, system = sshc.probe_info(getattr(r, "stdout", "") or "", w.ssh_user or "", w.host)
    audit(s, user=user, action="ssh.open", target_type="worker", target_id=w.id, ip=ip,
          details={"session": sid, "server": w.name, "max_session_s": settings.ssh_max_session_s, "idle_s": settings.ssh_idle_s})
    s.commit()
    st = sshc.new_state(uid=user.id, worker=str(w.id), sid=sid, ident=ident, cwd=cwd, system=system)
    return _ssh_page(request, user, s, w, st, notice=f"Подключено к {w.name}.")


@router.post("/ui/ssh/connect", response_class=HTMLResponse)
async def ssh_connect_picked(req: SshConnectReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                             s: Session = Depends(get_session)):
    """Кнопка «Подключиться» рядом с выпадающим списком серверов."""
    wid = opt_uuid(req.worker, "worker")
    if wid is None:
        return _ssh_page(request, user, s, None, error="Выберите сервер в списке.", status=422)
    return await _ssh_connect(request, user, s, _ssh_worker(s, wid))


@router.post("/ui/ssh/{worker_id}/connect", response_class=HTMLResponse)
async def ssh_connect(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                      s: Session = Depends(get_session)):
    """Открыть SSH-сеанс с сервером. Только по этой кнопке: ни одна страница сайта сама к серверам не подключается."""
    return await _ssh_connect(request, user, s, _ssh_worker(s, worker_id))


class SshRunReq(BaseModel):
    command: str = ""            # строка из поля ввода
    quick: str = ""              # или кнопка быстрой команды
    state: str = ""              # подписанное состояние сеанса (скрытое поле формы)


@router.post("/ui/ssh/{worker_id}/run", response_class=HTMLResponse)
async def ssh_run(worker_id: uuid.UUID, req: SshRunReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                  s: Session = Depends(get_session)):
    """Выполнить команду в открытом сеансе через серверную часть координатора: политика, аудит, ограничение времени и объёма."""
    import asyncio

    import asyncssh

    from lc_common.logging import mask_secrets
    from lc_coordinator.ssh.gateway import GatewayError
    from lc_coordinator.ssh.policy import CommandPolicy

    w = _ssh_worker(s, worker_id)
    ip = _ip(request)
    st, why, raw = _ssh_state(request, user, w, req.state)
    if st is None:
        if why in ("max_session", "idle_timeout"):
            _ssh_close_audit(s, user, w, raw, why, ip, request)
        msg = sshc.REASONS.get(why or "bad", "") if req.state else "Сначала нажмите «Подключиться»."
        if _ssh_wants_json(request):
            return _ssh_json(request, None, error=msg)
        return _ssh_page(request, user, s, w, error=msg)
    line = (req.quick or req.command).strip()
    sid, cwd = st["sid"], st["cwd"]
    err: str | None = None
    entry: dict[str, Any] | None = None
    decision = CommandPolicy().check(line)
    if line in ("exit", "logout"):                    # как в настоящей оболочке: выход закрывает сеанс
        _ssh_close_audit(s, user, w, raw, "client_closed", ip, request)
        return _ok("Сеанс SSH завершён", redirect=f"/ssh/{w.id}")
    if line in ("clear", "cls"):                      # очистка экрана выполняется на сайте, на сервер не ходим
        st["h"] = []
    elif not line:                                    # пустой Enter: просто новое приглашение
        entry = {"cwd": cwd, "cmd": "", "out": "", "rc": None}
    elif "\n" in line or "\r" in line:
        err = "Команда должна быть в одной строке."
    elif not decision.allowed:
        audit(s, user=user, action="ssh.command_denied", target_type="worker", target_id=w.id, ip=ip,
              details=mask_secrets({"session": sid, "command": line[:500], "rule": decision.rule}))
        s.commit()
        err = f"команда заблокирована политикой: {decision.message}"
        entry = {"cwd": cwd, "cmd": line[:1000], "out": err, "rc": None, "bad": True}
    else:
        audit(s, user=user, action="ssh.command", target_type="worker", target_id=w.id, ip=ip,
              details=mask_secrets({"session": sid, "command": line[:500], "rule": decision.rule}))
        s.commit()
        pool = _ssh_pool(request)

        async def run_on(conn):
            return await asyncio.wait_for(conn.run(sshc.wrap_command(cwd, line), check=False, stderr=asyncssh.STDOUT),
                                          timeout=SSH_RUN_TIMEOUT_S)

        try:
            conn = pool.take(sid)                     # соединение сеанса уже открыто на этом координаторе — без нового рукопожатия
            r = None
            if conn is not None:
                try:
                    r = await run_on(conn)
                except asyncio.TimeoutError:          # команда идёт слишком долго: соединение закрываем, повторять нельзя
                    sshc._close(conn)
                    raise
                except (asyncssh.ChannelOpenError, asyncssh.DisconnectError, ConnectionError):
                    sshc._close(conn)                 # соединение умерло, пока простаивало (сервер перезагрузили, сеть): откроем новое
                    conn = None
            if conn is None:
                conn = await request.app.state.ssh_connector.connect(_ssh_target(w))
                try:
                    r = await run_on(conn)
                except BaseException:
                    sshc._close(conn)
                    raise
            pool.put(sid, conn)
            text, new_cwd, rc = sshc.parse_output(f"{r.stdout or ''}{getattr(r, 'stderr', '') or ''}")
            text = sshc.tidy_output(text.rstrip("\n"))
            out = text[:SSH_OUTPUT_MAX] + ("\n… вывод обрезан" if len(text) > SSH_OUTPUT_MAX else "")    # пусто — как в bash: ничего не печатаем
            entry = {"cwd": cwd, "cmd": line[:1000], "out": out, "rc": rc if rc is not None else r.exit_status}
            st["cwd"] = new_cwd or cwd
        except GatewayError as e:
            err = str(e)
        except asyncio.TimeoutError:
            err = f"команда не завершилась за {SSH_RUN_TIMEOUT_S} с и прервана"
            entry = {"cwd": cwd, "cmd": line[:1000], "out": err, "rc": None, "bad": True}
        except (asyncssh.Error, OSError) as e:
            err = f"соединение с сервером оборвалось ({type(e).__name__}) — повторите команду"
            entry = {"cwd": cwd, "cmd": line[:1000], "out": err, "rc": None, "bad": True}
    if entry is not None:
        st["h"] = sshc.trim_history(st["h"] + [entry])
    st["t"] = time.time()
    if _ssh_wants_json(request):
        return _ssh_json(request, st, error=err)
    return _ssh_page(request, user, s, w, st, error=err)


class SshStateReq(BaseModel):
    state: str = ""


@router.post("/ui/ssh/{worker_id}/clear", response_class=HTMLResponse)
def ssh_clear(worker_id: uuid.UUID, req: SshStateReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
              s: Session = Depends(get_session)):
    """Очистить экран консоли (сеанс остаётся открытым)."""
    w = _ssh_worker(s, worker_id)
    st, why, _ = _ssh_state(request, user, w, req.state)
    if st is None:
        msg = sshc.REASONS.get(why or "bad", "")
        if _ssh_wants_json(request):
            return _ssh_json(request, None, error=msg)
        return _ssh_page(request, user, s, w, error=msg)
    st["h"], st["t"] = [], time.time()
    if _ssh_wants_json(request):
        return _ssh_json(request, st)
    return _ssh_page(request, user, s, w, st)


@router.post("/ui/ssh/{worker_id}/disconnect")
def ssh_disconnect(worker_id: uuid.UUID, req: SshStateReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                   s: Session = Depends(get_session)):
    """Завершить сеанс по кнопке «Отключиться» (в аудит попадает длительность)."""
    w = _ssh_worker(s, worker_id)
    _, _, raw = _ssh_state(request, user, w, req.state)
    _ssh_close_audit(s, user, w, raw, "client_closed", _ip(request), request)
    return _ok("Сеанс SSH завершён", redirect=f"/ssh/{w.id}")


# ----------------------------------------------------------------- задания

@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    rows = [svc.job_out(s, j, with_stats=False) for j in jobs_list(s)]
    return render(request, "jobs.html", user, jobs=rows, page="jobs", example=EXAMPLE_YAML,
                  registry=vm.workers_vm(s, None))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_page(request: Request, job_id: int, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    j = s.get(m.Job, job_id)
    if not j:
        raise HTTPException(404, "задание не найдено")
    links = s.execute(select(m.JobWorker, m.Worker).join(m.Worker, m.Worker.id == m.JobWorker.worker_id)
                      .where(m.JobWorker.job_id == job_id).order_by(m.Worker.name)).all()
    history = svc.list_events(s, job_id, limit=40)
    history = [e for e in history if (e.op or "").startswith(("job.", "server.", "coordinator", "alert."))][:25]
    jc = j.config.get("job", {})
    in_job = {w.name for _, w in links}
    spare = [w for w in vm.workers_vm(s, None) if w["name"] not in in_job]
    return render(request, "job.html", user, j=j, links=links, history=history, jc=jc, page="jobs",
                  out=svc.job_out(s, j), states=JobState, spare=spare,
                  insights=frag(request, "f_insights.html", user, ins=insightsvc.job_insights(s, j), job=j))


EXAMPLE_YAML = """job:
  range: {from: 0, to: 500000}      # или "[A,B]", "A", "[A,]", пусто
  threads: 8                         # глобально; на сервере можно задать индивидуально
  request_timeout_seconds: 20
  max_retries: 4
  global_rate_limit_rps: 2
  stop_on_consecutive_missing: null
servers:
  - name: worker-01
    host: 192.168.10.11
    ssh_port: 22
    ssh_user: downloader
    ssh_key: /run/secrets/worker-01-key
    threads: 8
    storage_path: /data/videos
    min_free_space_gb: 20
"""


# ----------------------------------------------------------------- действия (JSON)

def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _ok(message: str = "Готово", **extra) -> JSONResponse:
    return JSONResponse({"ok": True, "message": message, **extra})


def _err(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "message": message}, status_code=status)


class CreateReq(BaseModel):
    name: str = ""
    config_yaml: str


@router.post("/ui/jobs/create")
def ui_create(req: CreateReq, request: Request, user: CurrentUser = Depends(need(Role.operator)),
              s: Session = Depends(get_session)):
    try:
        cfg = JobConfig.load_yaml(req.config_yaml)
    except ValidationError as e:
        return _err("; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()), 422)
    except Exception as e:  # noqa: BLE001 — ошибки YAML
        return _err(f"некорректный YAML: {e.__class__.__name__}", 422)
    try:
        job, tokens = svc.create_job(s, cfg, user, req.name, _ip(request))
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)
    s.commit()
    return _ok("Задание создано", redirect=f"/jobs/{job.id}", enrollment_tokens=tokens)


class SimpleJobReq(BaseModel):
    """Простая форма создания задания (без YAML): диапазон, серверы из реестра, скорость; остальное — разумные значения."""
    name: str = ""
    range_from: int | None = None
    range_to: int | None = None
    srv: dict[str, str] = {}         # отмеченные серверы: имя -> "on"
    thr: dict[str, int] = {}         # потоки по серверам (необязательно)
    rate: float = 5.0
    chunk: int | None = None          # пусто — размер блока подбирается по диапазону и числу серверов
    retries: int = 4
    timeout: float = 20.0
    url: str | None = None
    stop_missing: int | None = None


def _validation_text(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())


@router.post("/ui/jobs/create-simple")
def ui_create_simple(req: SimpleJobReq, request: Request, user: CurrentUser = Depends(need(Role.operator)),
                     s: Session = Depends(get_session)):
    try:
        cfg = svc.build_simple_config(
            s, range_from=req.range_from, range_to=req.range_to, servers=list(req.srv), threads=req.thr,
            rate_limit_rps=req.rate, chunk_size=req.chunk, max_retries=req.retries, request_timeout_s=req.timeout,
            url_template=req.url, stop_on_consecutive_missing=req.stop_missing)
        job, _ = svc.create_job(s, cfg, user, req.name, _ip(request))
    except ValidationError as e:
        s.rollback()
        return _err(_validation_text(e), 422)
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)
    s.commit()
    return _ok("Задание создано. Нажмите «Запустить».", redirect=f"/jobs/{job.id}")


class LiveReq(BaseModel):
    threads: dict[str, int] | None = None
    threads_global: int | None = None
    global_rate_limit_rps: float | None = None
    download_rate_limit_rps: float | None = None
    worker_rate_limits: dict[str, float | None] | None = None
    download_threads: dict[str, int] | None = None
    bandwidth_limit_mbps: float | None = None
    bandwidth_auto: bool | None = None


@router.post("/ui/jobs/{job_id}/live")
def ui_live(job_id: int, req: LiveReq, request: Request, user: CurrentUser = Depends(need(Role.operator)),
            s: Session = Depends(get_session)):
    try:
        svc.update_live(s, job_id, user, _ip(request), **req.model_dump(exclude_none=True))
        s.commit()
        return _ok("Параметры применены без остановки задания", reload=True)
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)


@router.post("/ui/jobs/{job_id}/servers")
def ui_add_server(job_id: int, sc: ServerCfg, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                  s: Session = Depends(get_session)):
    try:
        w, tok = svc.add_server(s, job_id, sc, user, _ip(request))
        s.commit()
        return _ok("Сервер добавлен", enrollment_token=tok, reload=False)
    except (svc.JobError, ValueError) as e:
        s.rollback()
        return _err(str(e), getattr(e, "status", 422))


class EnabledReq(BaseModel):
    enabled: bool


@router.post("/ui/jobs/{job_id}/servers/{name}/enabled")
def ui_server_enabled(job_id: int, name: str, req: EnabledReq, request: Request,
                      user: CurrentUser = Depends(need(Role.operator)), s: Session = Depends(get_session)):
    try:
        svc.set_server_enabled(s, job_id, name, req.enabled, user, _ip(request))
        s.commit()
        return _ok("Сервер включён" if req.enabled else "Сервер отключён", reload=True)
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)


class AttachReq(BaseModel):
    name: str
    threads: int | None = None


@router.post("/ui/jobs/{job_id}/attach")
def ui_attach_server(job_id: int, req: AttachReq, request: Request, user: CurrentUser = Depends(need(Role.operator)),
                     s: Session = Depends(get_session)):
    """Добавить в работающее задание сервер из реестра (без остановки задания)."""
    w = s.scalars(select(m.Worker).where(m.Worker.name == req.name)).first()
    if w is None:
        return _err("сервер не найден", 404)
    try:
        svc.add_server(s, job_id, svc.server_cfg_of(w, req.threads), user, _ip(request))
        s.commit()
        return _ok(f"Сервер {req.name} добавлен в задание", reload=True)
    except ValidationError as e:
        s.rollback()
        return _err(_validation_text(e), 422)
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)


class AddServerReq(BaseModel):
    """Минимум для добавления сервера: имя, адрес, потоки. Остальное — разумные значения (меняются в «Дополнительно»)."""
    name: str
    host: str
    threads: int = 8
    ssh_port: int = 22
    ssh_user: str = "downloader"
    ssh_key: str = "/run/secrets/worker-key"
    storage_path: str = "/data/videos"
    min_free_space_gb: float = 5.0
    install: bool = True


@router.post("/ui/servers/add")
async def ui_add_server_simple(req: AddServerReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                               s: Session = Depends(get_session)):
    """Добавить сервер одним действием: запись в реестр, проверка SSH, установка и запуск агента."""
    from lc_coordinator.api import workers as wapi

    try:
        sc = ServerCfg.model_validate(req.model_dump(exclude={"install"}))
        w, tok = svc.register_server(s, sc, user, _ip(request))
        s.commit()
    except ValidationError as e:
        s.rollback()
        return _err(_validation_text(e), 422)
    if not req.install:
        return _ok("Сервер добавлен в список", enrollment_token=tok, reload=True)
    chk = await wapi.check_worker(w.id, request, user, s)
    if not chk["ok"]:
        return _err(f"Сервер добавлен в список, но по SSH подключиться не удалось ({chk['error']}). Проверьте адрес, пользователя "
                    "и ключ и нажмите «Подключить» у этого сервера.", 502)
    try:
        r = await wapi.deploy_agent(w.id, request, 60.0, user, s)
    except HTTPException as e:
        return _err(f"Сервер добавлен, установка агента не удалась: {e.detail}", e.status_code)
    if not r["ok"]:
        return _err(f"Сервер добавлен, но установить агента не удалось: {r['error']}", 502)
    note = "агент работает и готов брать задания" if r["registered"] else "агент запущен, подключение ещё подтверждается (подождите минуту)"
    return _ok(f"Сервер {req.name} добавлен: {note}", reload=True)


# универсальный маршрут — строго после специфичных (live, servers), иначе перехватит их
@router.post("/ui/jobs/{job_id}/{action}")
def ui_action(job_id: int, action: str, request: Request, user: CurrentUser = Depends(need(Role.operator)),
              s: Session = Depends(get_session)):
    if action not in ("start", "pause", "resume", "stop", "restart", "retry-failed"):
        raise HTTPException(404)
    try:
        if action == "retry-failed":
            n = svc.retry_failed(s, job_id, user, _ip(request))
            s.commit()
            return _ok(f"Возвращено в обработку: {n}", reload=True)
        job = getattr(svc, action)(s, job_id, user, _ip(request))
        s.commit()
        return _ok(f"Состояние: {ru(job.state)} ({job.state})", reload=True)
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)


# ----------------------------------------------------------------- библиотека (скачанные файлы)

LIB_PER_PAGE = 24
SHELF_SIZE = 12                 # карточек на одной полке-карусели
THUMB_RETRY_S = 600             # после неудачи кадр для этого файла заново не запрашиваем 10 минут


@router.get("/library", response_class=HTMLResponse)
def library_page(request: Request, q: str | None = None, worker: str | None = None, job: str | None = None,
                 sort: str | None = None, page_no: int = Query(1, ge=1), user: CurrentUser = Depends(web_user),
                 s: Session = Depends(get_session)):
    sort = sort if sort in libsvc.SORTS else None
    rows, total, size = libsvc.list_library(s, q=q or None, worker=worker or None, job_id=opt_int(job, "job"),
                                            limit=LIB_PER_PAGE, offset=(page_no - 1) * LIB_PER_PAGE, sort=sort)
    workers = [w.name for w in s.scalars(select(m.Worker).order_by(m.Worker.name))]
    qs = urlencode({k: v for k, v in dict(q=q, worker=worker, job=job, sort=sort).items() if v not in (None, "")})
    filtered = bool(q or worker or job)
    # витрина «как на YouTube»: полки с каруселями показываем, пока нет поиска и фильтров
    shelves = []
    if not filtered and page_no == 1 and sort is None and total:
        recent, _, _ = libsvc.list_library(s, limit=SHELF_SIZE)
        shelves.append({"id": "recent", "title": "Недавно скачанные", "rows": recent, "more": None})
        for name, count in libsvc.server_counts(s):
            part, _, _ = libsvc.list_library(s, worker=name, limit=SHELF_SIZE)
            shelves.append({"id": f"srv-{len(shelves)}", "title": f"Сервер {name}", "rows": part,
                            "more": f"/library?worker={quote(name)}" if count > SHELF_SIZE else None})
    pool = libsvc.suggestions(s)
    return render(request, "library.html", user, rows=rows, total=total, size=size, page_no=page_no, per=LIB_PER_PAGE,
                  workers=workers, jobs=jobs_list(s), qs=qs, filtered=filtered, shelves=shelves, suggest=pool, sorts=libsvc.SORTS,
                  maybe=libsvc.did_you_mean(q, pool) if q and not total else [],
                  f=dict(q=q or "", worker=worker or "", job=job or "", sort=sort or "new"), page="library")


@router.get("/library/file/{file_id}/thumb")
async def library_thumb(file_id: int, request: Request, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    """Превью-кадр для плитки библиотеки. Нет кадра (нет ffmpeg на сервере, сервер выключен) — цветная заглушка, а не ошибка."""
    import asyncio

    def fallback(ext_id: int) -> Response:
        return Response(libsvc.placeholder_svg(ext_id), media_type="image/svg+xml",
                        headers={"Cache-Control": "private, max-age=120", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "default-src 'none'"})

    try:
        f, w, ext_id = libsvc.get_file(s, file_id)
    except svc.JobError as e:
        return _lib_error(e)
    try:
        folder, path = libsvc.safe_paths(f, w, ext_id)
    except svc.JobError:
        return fallback(ext_id)
    duration = libsvc._duration(s.scalar(select(m.MediaMetadata).join(m.Item, m.Item.id == m.MediaMetadata.item_id)
                                         .where(m.Item.external_id == ext_id).limit(1)))
    s.expunge_all()
    s.rollback()                        # не держим соединение с БД, пока ходим на сервер
    st = request.app.state
    failed = getattr(st, "thumb_failed", None)
    if failed is None:
        failed = st.thumb_failed = {}
        st.thumb_slots = asyncio.Semaphore(4)           # не больше четырёх одновременных обращений к серверам за кадрами
    if time.monotonic() - failed.get(file_id, -1e9) < THUMB_RETRY_S:
        return fallback(ext_id)
    try:
        async with st.thumb_slots:
            data = await asyncio.wait_for(libsvc.load_thumb(st.ssh_connector, w, folder, path, duration), timeout=45)
    except (svc.JobError, asyncio.TimeoutError, OSError):
        data = None
    if data is None:
        failed[file_id] = time.monotonic()
        return fallback(ext_id)
    failed.pop(file_id, None)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


def _lib_error(e: svc.JobError) -> JSONResponse:
    return JSONResponse({"ok": False, "message": str(e)}, status_code=e.status)


@router.get("/library/watch/{file_id}", response_class=HTMLResponse)
async def library_watch(file_id: int, request: Request, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    """Страница просмотра: обычный <video> с перемоткой (без скриптов); звук отдельным файлом — рядом <audio>."""
    try:
        f, w, ext_id = libsvc.get_file(s, file_id)
        _, path = libsvc.safe_paths(f, w, ext_id)
        title = s.scalar(select(m.MediaMetadata.title).join(m.Item, m.Item.id == m.MediaMetadata.item_id)
                         .where(m.Item.external_id == ext_id).limit(1)) or f"ID {ext_id}"
        s.expunge_all()
        s.rollback()
        info = await libsvc.file_info(request.app.state.ssh_connector, w, path)
    except svc.JobError as e:
        resp = render(request, "library_watch.html", user, page="library", error=str(e), title="Просмотр", file_id=None)
        resp.status_code = e.status
        return resp
    ext = path.suffix.lstrip(".").lower()
    return render(request, "library_watch.html", user, page="library", error=None, title=title, file_id=file_id,
                  playable=ext in libsvc.PLAYABLE, audio=info["audio"] is not None)


@router.get("/library/file/{file_id}/info")
async def library_info(file_id: int, request: Request, user: CurrentUser = Depends(web_user),
                       s: Session = Depends(get_session)):
    """Данные для плеера: есть ли файл на сервере, размер, отдельная звуковая дорожка."""
    try:
        f, w, ext_id = libsvc.get_file(s, file_id)
        folder, path = libsvc.safe_paths(f, w, ext_id)
        s.expunge_all()
        s.rollback()                       # не держим соединение с БД, пока файл отдаётся браузеру
        info = await libsvc.file_info(request.app.state.ssh_connector, w, path)
    except svc.JobError as e:
        return _lib_error(e)
    ext = path.suffix.lstrip(".").lower()
    return {"ok": True, "id": ext_id, "name": path.name, "size": info["size"], "audio": info["audio"] is not None,
            "playable": ext in libsvc.PLAYABLE, "mime": libsvc.PLAYABLE.get(ext, "application/octet-stream")}


@router.get("/library/file/{file_id}/media")
async def library_media(file_id: int, request: Request, track: str = "video", dl: int = 0,
                        user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    """Потоковая отдача файла с рабочего сервера (HTTP Range: перемотка работает). track=audio — отдельная звуковая дорожка."""
    if track not in ("video", "audio"):
        return JSONResponse({"ok": False, "message": "track: video или audio"}, status_code=422)
    try:
        f, w, ext_id = libsvc.get_file(s, file_id)
        _, path = libsvc.safe_paths(f, w, ext_id)
        s.expunge_all()
        s.rollback()                       # не держим соединение с БД, пока файл отдаётся браузеру
        if track == "audio":
            path = libsvc.audio_sibling(path)
        rf = await libsvc.RemoteFile.open(request.app.state.ssh_connector, w, path)
    except svc.JobError as e:
        return _lib_error(e)
    ext = path.suffix.lstrip(".").lower()
    try:
        rng = libsvc.parse_range(request.headers.get("range"), rf.size)
    except ValueError:
        await rf.close()
        return JSONResponse({"ok": False, "message": "недопустимый диапазон"}, status_code=416,
                            headers={"Content-Range": f"bytes */{rf.size}"})
    start, end = rng if rng else (0, rf.size - 1)
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(max(0, end - start + 1)), "Cache-Control": "private, no-store",
               "X-Content-Type-Options": "nosniff"}
    if rng:
        headers["Content-Range"] = f"bytes {start}-{end}/{rf.size}"
    if dl:
        headers["Content-Disposition"] = f'attachment; filename="{ext_id}-{track}.{ext or "bin"}"'

    async def body():
        try:
            async for chunk in rf.iter_range(start, end):
                yield chunk
        finally:
            await rf.close()

    if rf.size == 0:
        await rf.close()
        return StreamingResponse(iter(()), status_code=200, headers=headers, media_type=libsvc.PLAYABLE.get(ext, "application/octet-stream"))
    return StreamingResponse(body(), status_code=206 if rng else 200, headers=headers,
                             media_type=libsvc.PLAYABLE.get(ext, "application/octet-stream"))


@router.post("/ui/library/{file_id}/delete")
async def library_delete(file_id: int, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                         s: Session = Depends(get_session)):
    """Удалить файлы материала с рабочего сервера и скрыть их в библиотеке (только администратор)."""
    try:
        f, w, ext_id = libsvc.get_file(s, file_id)
        r = await libsvc.delete_file(s, request.app.state.ssh_connector, f, w, ext_id, user, _ip(request))
        s.commit()
    except svc.JobError as e:
        s.rollback()
        return _err(str(e), e.status)
    return _ok(f"ID {r['item']}: файлы удалены с сервера {r['server']}", reload=True)


# ----------------------------------------------------------------- результаты, журналы, аудит

@router.get("/items", response_class=HTMLResponse)
def items_page(request: Request, job: str | None = None, status: str | None = None, worker: str | None = None,
               from_id: str | None = None, to_id: str | None = None, q: str | None = None,
               page_no: int = Query(1, ge=1), user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    j = pick_job(s, opt_int(job, "job"))
    f_id, t_id = opt_int(from_id, "from_id"), opt_int(to_id, "to_id")
    rows, total, err = [], 0, None
    per = 100
    if j:
        try:
            rows, total = svc.list_items(s, j.id, status=status or None, worker=worker or None, from_id=f_id,
                                         to_id=t_id, q=q or None, limit=per, offset=(page_no - 1) * per)
        except svc.JobError as e:
            err = str(e)
    qs = "&".join(f"{k}={v}" for k, v in dict(status=status, worker=worker, from_id=f_id, to_id=t_id, q=q).items()
                  if v not in (None, ""))
    workers = [w.name for w in s.scalars(select(m.Worker).order_by(m.Worker.name))]
    return render(request, "items.html", user, job=j, jobs=jobs_list(s), rows=rows, total=total, page_no=page_no,
                  per=per, err=err, qs=qs, workers=workers, statuses=[e.value for e in ItemStatus], page="items",
                  f=dict(status=status or "", worker=worker or "", from_id=f_id, to_id=t_id, q=q or ""))


@router.get("/logs", response_class=HTMLResponse)
def logs_page(request: Request, job: str | None = None, worker: str | None = None, item: str | None = None,
              level: str | None = None, q: str | None = None, status: str | None = None,
              since: str | None = None, until: str | None = None, user: CurrentUser = Depends(web_user),
              s: Session = Depends(get_session)):
    jid, wid, iid = opt_int(job, "job"), opt_uuid(worker, "worker"), opt_int(item, "item")
    d_since, d_until = opt_dt(since, "since"), opt_dt(until, "until")
    rows = svc.list_events(s, jid, level=level or None, worker_id=wid, item_id=iid, q=q or None,
                           status=status or None, since=d_since, until=d_until, limit=300)
    names = {w.id: w.name for w in s.scalars(select(m.Worker))}
    return render(request, "logs.html", user, rows=rows, names=names, jobs=jobs_list(s), page="logs",
                  workers=list(names.items()),
                  f=dict(job=jid, worker=str(wid) if wid else "", item=iid, level=level or "", q=q or "",
                         status=status or "", since=d_since.isoformat() if d_since else "",
                         until=d_until.isoformat() if d_until else ""))


@router.get("/audit", response_class=HTMLResponse)
def audit_page(request: Request, actor: str | None = None, action: str | None = None,
               user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    q = select(m.AuditLog)
    if actor:
        q = q.where(m.AuditLog.actor == actor)
    if action:
        q = q.where(m.AuditLog.action.ilike(f"%{action}%"))
    rows = s.scalars(q.order_by(m.AuditLog.id.desc()).limit(300)).all()
    return render(request, "audit.html", user, rows=rows, page="audit", f=dict(actor=actor or "", action=action or ""))


# ----------------------------------------------------------------- раздел 24: сводка по заданию, трассировка, система

from lc_coordinator.services import ha as hasvc  # noqa: E402
from lc_coordinator.services import insights as insightsvc  # noqa: E402
from lc_coordinator.services import notify as notifysvc  # noqa: E402
from lc_coordinator.services import quotas as quotasvc  # noqa: E402
from lc_coordinator.services import rollout as rolloutsvc  # noqa: E402
from lc_coordinator.services import tracing as tracesvc  # noqa: E402


@router.get("/ui/f/insights/{job_id}", response_class=HTMLResponse)
def f_insights(request: Request, job_id: int, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    j = s.get(m.Job, job_id)
    if not j:
        raise HTTPException(404, "задание не найдено")
    return render(request, "f_insights.html", user, ins=insightsvc.job_insights(s, j), job=j)


@router.get("/traces", response_class=HTMLResponse)
def traces_page(request: Request, job: str | None = None, user: CurrentUser = Depends(web_user),
                s: Session = Depends(get_session)):
    jid = opt_int(job, "job")
    return render(request, "traces.html", user, rows=tracesvc.list_traces(s, job_id=jid, limit=60), page="traces",
                  jobs=jobs_list(s), job_id=jid)


@router.get("/traces/{trace_id}", response_class=HTMLResponse)
def trace_page(request: Request, trace_id: str, user: CurrentUser = Depends(web_user), s: Session = Depends(get_session)):
    tr = tracesvc.get_trace(s, trace_id.lower())
    if tr is None:
        raise HTTPException(404, "трейс не найден")
    width, total = 760.0, max(tr["duration_ms"], 1.0)
    for i, sp in enumerate(tr["spans"]):        # геометрия диаграммы Ганта считается на сервере (без скриптов и inline-стилей)
        sp["x"] = round(sp["offset_ms"] / total * width, 1)
        sp["w"] = max(2.0, round((sp["duration_ms"] or 0) / total * width, 1))
        sp["y"] = 4 + i * 22
    return render(request, "trace.html", user, tr=tr, height=8 + 22 * len(tr["spans"]), width=int(width), page="traces")


def _system_ctx(s: Session) -> dict:
    users = []
    for u in s.scalars(select(m.User).order_by(m.User.username)):
        role = user_role(s, u.id)
        users.append({"id": u.id, "username": u.username, "role": role.name if role else "—",
                      "quota": quotasvc.effective_quota(s, u.id), "usage": quotasvc.usage(s, u.id)})
    return {"nodes": hasvc.list_nodes(s), "rollout": rolloutsvc.status(s), "users": users,
            "default_quota": quotasvc.default_quota(s), "quota_fields": quotasvc.FIELDS,
            "channels": [notifysvc.public_channel(c) for c in s.scalars(select(m.NotificationChannel).order_by(m.NotificationChannel.name))],
            "notifications": notifysvc.recent(s, 15)}


@router.get("/system", response_class=HTMLResponse)
def system_page(request: Request, user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    body = frag(request, "f_system.html", user, **_system_ctx(s), self_node=getattr(request.app.state, "node_id", ""))
    return render(request, "system.html", user, page="system", tab="system", frag=body)


@router.get("/ui/f/system", response_class=HTMLResponse)
def f_system(request: Request, user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    return render(request, "f_system.html", user, **_system_ctx(s), self_node=getattr(request.app.state, "node_id", ""))


class RolloutBody(BaseModel):
    enabled: bool
    reset_failures: bool = False


@router.post("/ui/system/rollout")
def ui_rollout(req: RolloutBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
               s: Session = Depends(get_session)):
    rolloutsvc.set_enabled(s, req.enabled, user, _ip(request), req.reset_failures)
    s.commit()
    return _ok("Автообновление агентов " + ("включено" if req.enabled else "выключено"), reload=True)


class QuotaBody(BaseModel):
    max_active_jobs: int | None = None
    max_running_jobs: int | None = None
    max_ids_per_job: int | None = None
    max_servers_per_job: int | None = None
    max_total_bytes: int | None = None


@router.post("/ui/system/quota/default")
def ui_quota_default(req: QuotaBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                     s: Session = Depends(get_session)):
    vals = req.model_dump()
    quotasvc.set_default_quota(s, vals)
    audit(s, user=user, action="quota.default", ip=_ip(request), details=vals)
    s.commit()
    return _ok("Квота по умолчанию сохранена", reload=True)


@router.post("/ui/system/quota/{user_id}")
def ui_quota_user(user_id: int, req: QuotaBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                  s: Session = Depends(get_session)):
    if s.get(m.User, user_id) is None:
        raise HTTPException(404, "пользователь не найден")
    quotasvc.set_user_quota(s, user_id, req.model_dump())            # пустое поле = без ограничения
    audit(s, user=user, action="quota.set", target_type="user", target_id=user_id, ip=_ip(request), details=req.model_dump())
    s.commit()
    return _ok("Квота сохранена", reload=True)


class ChannelBody(BaseModel):
    name: str
    kind: str
    min_level: str = "WARNING"
    config: dict[str, Any]


@router.post("/ui/system/channel")
def ui_channel_create(req: ChannelBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                      s: Session = Depends(get_session)):
    cfg = dict(req.config)
    if isinstance(cfg.get("to_addrs"), str):
        cfg["to_addrs"] = [a.strip() for a in cfg["to_addrs"].split(",") if a.strip()]
    try:
        cfg = notifysvc.validate_config(req.kind, cfg)
    except ValueError as e:
        return _err(str(e), 422)
    if req.min_level.upper() not in notifysvc.LEVELS:
        return _err("недопустимый уровень", 422)
    if s.scalars(select(m.NotificationChannel).where(m.NotificationChannel.name == req.name[:64])).first():
        return _err("канал с таким именем уже существует", 409)
    ch = m.NotificationChannel(name=req.name[:64], kind=req.kind, config=cfg, min_level=req.min_level.upper(), enabled=True)
    s.add(ch)
    s.flush()
    audit(s, user=user, action="notify.channel.create", target_type="channel", target_id=ch.id, ip=_ip(request),
          details={"name": ch.name, "kind": ch.kind})
    s.commit()
    return _ok("Канал добавлен", reload=True)


@router.post("/ui/system/channel/{cid}/{action}")
def ui_channel_action(cid: int, action: str, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                      s: Session = Depends(get_session)):
    ch = s.get(m.NotificationChannel, cid)
    if ch is None:
        raise HTTPException(404, "канал не найден")
    if action == "test":
        try:
            notifysvc.send(ch, "LabCrawler [TEST] проверка канала", "Если вы видите это сообщение, канал настроен верно.",
                           "INFO", request.app.state.secrets)
        except (notifysvc.DeliveryError, ValueError) as e:
            return _err(f"Ошибка отправки: {str(e)[:150]}", 502)
        audit(s, user=user, action="notify.channel.test", target_type="channel", target_id=cid, ip=_ip(request))
        s.commit()
        return _ok("Тестовое сообщение отправлено")
    if action == "toggle":
        ch.enabled = not ch.enabled
    elif action == "delete":
        s.delete(ch)
    else:
        raise HTTPException(404)
    audit(s, user=user, action=f"notify.channel.{action}", target_type="channel", target_id=cid, ip=_ip(request))
    s.commit()
    return _ok("Готово", reload=True)


# ----------------------------------------------------------------- управление пользователями и уровнями доступа

@router.get("/users", response_class=HTMLResponse)
def users_page(request: Request, user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    resp = render(request, "users.html", user, page="users", tab="users",
                  users=usersvc.list_users(s), roles=usersvc.ROLE_INFO)
    resp.headers["Cache-Control"] = "no-store"
    return resp


class UserCreateBody(BaseModel):
    username: str = ""
    role: str = "viewer"
    password: str = ""


@router.post("/ui/users/create")
def ui_user_create(req: UserCreateBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                   s: Session = Depends(get_session)):
    try:
        u = usersvc.create_account(s, username=req.username, password=req.password, role_name=req.role,
                                   actor=user, ip=_ip(request))
        s.commit()
    except HTTPException as e:
        s.rollback()
        return _err(str(e.detail), e.status_code)
    return _ok(f"Пользователь {u.username} ({req.role.strip()}) добавлен", reload=True)


class UserRoleBody(BaseModel):
    role: str = ""


@router.post("/ui/users/{user_id}/role")
def ui_user_role(user_id: int, req: UserRoleBody, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                 s: Session = Depends(get_session)):
    try:
        res = usersvc.change_role(s, user_id, req.role, actor=user, ip=_ip(request))
        s.commit()
    except HTTPException as e:
        s.rollback()
        return _err(str(e.detail), e.status_code)
    return _ok(f"Уровень доступа для {res['username']} изменён: {usersvc.ROLE_TITLES.get(res['to'], res['to'])}", reload=True)


class UserResetPwBody(BaseModel):
    password: str = ""


@router.post("/ui/users/{user_id}/reset-password")
def ui_user_reset_password(user_id: int, req: UserResetPwBody, request: Request,
                           user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    try:
        target, generated = usersvc.reset_password(s, user_id, req.password, actor=user, ip=_ip(request))
        s.commit()
    except HTTPException as e:
        s.rollback()
        return _err(str(e.detail), e.status_code)
    if generated is not None:
        resp = render(request, "user_password.html", user, page="users", tab="users",
                      target_name=target.username, generated=generated)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return _ok(f"Пароль пользователя {target.username} обновлён", reload=True)


@router.post("/ui/users/{user_id}/delete")
def ui_user_delete(user_id: int, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                   s: Session = Depends(get_session)):
    try:
        res = usersvc.delete_account(s, user_id, actor=user, ip=_ip(request))
        s.commit()
    except HTTPException as e:
        s.rollback()
        return _err(str(e.detail), e.status_code)
    return _ok(f"Пользователь {res['username']} удалён", reload=True)


# ----------------------------------------------------------------- управление сервером по SSH из интерфейса

@router.post("/ui/workers/{worker_id}/check")
async def ui_worker_check(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                          s: Session = Depends(get_session)):
    from lc_coordinator.api import workers as wapi

    r = await wapi.check_worker(worker_id, request, user, s)
    if r["ok"]:
        return _ok(f"Сервер доступен по SSH ({r['latency_ms']:.0f} мс)")
    return _err(f"Сервер недоступен: {r['error']}", 502)


@router.post("/ui/workers/{worker_id}/deploy")
async def ui_worker_deploy(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                           s: Session = Depends(get_session)):
    from lc_coordinator.api import workers as wapi

    try:
        r = await wapi.deploy_agent(worker_id, request, 60.0, user, s)
    except HTTPException as e:
        return _err(str(e.detail), e.status_code)
    if not r["ok"]:
        return _err(f"Установка не удалась: {r['error']}", 502)
    note = "агент зарегистрирован и работает" if r["registered"] else "агент запущен, регистрация ещё не подтверждена"
    return _ok(f"Агент установлен ({r['mode']}, сборка {r['build_id']}): {note}", reload=True)


@router.post("/ui/workers/{worker_id}/rotate-token")
def ui_worker_rotate(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                     s: Session = Depends(get_session)):
    from lc_coordinator.api import workers as wapi

    r = wapi.rotate_token(worker_id, request, user, s)
    return _ok("Токен отозван. Новый токен регистрации показан ниже (один раз).", enrollment_token=r["enrollment_token"])


@router.post("/ui/workers/{worker_id}/delete")
def ui_worker_delete(worker_id: uuid.UUID, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                     s: Session = Depends(get_session)):
    try:
        res = wsvc.delete_worker(s, worker_id, user=user, ip=_ip(request))
        s.commit()
    except HTTPException as e:
        s.rollback()
        return _err(str(e.detail), e.status_code)
    msg = f"Сервер {res['name']} удалён"
    if res["released_chunks"]:
        msg += f" (возвращено блоков в очередь: {res['released_chunks']})"
    if res["files"]:
        msg += f"; в библиотеке остались записи о {res['files']} файлах этого сервера"
    return _ok(msg, redirect="/workers")
