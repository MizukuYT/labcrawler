"""Подключение сервера на сайте по логину и паролю: форма → фоновая подготовка и установка агента → страница прогресса.

Состояние процесса хранится не в памяти, а в журнале событий (`events`, op=onboard, data.sid): координаторов два за балансировщиком,
страница прогресса может открыться на любом. Пароль и ключ Tailscale в память фоновой задачи попадают из формы и дальше никуда
не записываются (ни в базу, ни в журнал, ни в аудит).
"""
from __future__ import annotations

import asyncio
import re
import secrets as pysecrets
import shlex
import uuid
from types import SimpleNamespace
from urllib.parse import urlencode, urlparse

import asyncssh
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_common.logging import get_logger
from lc_coordinator import models as m
from lc_coordinator.config import ServerCfg
from lc_coordinator.db import get_session, session_scope
from lc_coordinator.security import CurrentUser, Role, issue_enrollment_token
from lc_coordinator.services import jobs as svc
from lc_coordinator.services.audit import audit
from lc_coordinator.ssh import onboard as ob
from lc_coordinator.web.views import _err, _ip, _ok, need, render

router = APIRouter(include_in_schema=False)
log = get_logger(component="onboarding")

KEY_REF = "/run/secrets/worker-key"                  # ключ, которым координатор ходит на серверы (тот же, что у «Добавить сервер»)
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
LEVEL = {"ok": "INFO", "info": "INFO", "warn": "WARNING", "fail": "ERROR"}


class OnboardReq(BaseModel):
    name: str
    host: str
    user: str
    password: str = ""               # вход по паролю…
    private_key: str = ""            # …или по приватному ключу (текст файла id_ed25519 / *.pem)
    key_passphrase: str = ""
    port: int = 22
    sudo_password: str = ""
    tailscale_key: str = ""
    coordinator_ts_ip: str = ""
    via_worker: str = ""             # необязательно: UUID уже подключённого сервера (SSH-прокси для другой локальной сети)
    threads: int = 8


def _load_key(req: OnboardReq):
    """Приватный ключ из формы (только в памяти). Бросает ValueError/KeyImportError/KeyEncryptionError, если не читается."""
    text = req.private_key.strip().replace("\r\n", "\n") + "\n"
    return asyncssh.import_private_key(text, req.key_passphrase or None)


def _validate(req: OnboardReq) -> str | None:
    if not NAME_RE.match(req.name.strip()):
        return "Имя: латинские буквы, цифры, точка, дефис и подчёркивание (до 64 знаков)."
    if not ob.HOST_RE.match(req.host.strip()):
        return "Адрес: IP или имя сервера без пробелов."
    if not USER_RE.match(req.user.strip()):
        return "Логин: латинские буквы, цифры, точка, дефис и подчёркивание."
    if not req.password and not req.private_key.strip():
        return "Введите пароль или вставьте приватный ключ."
    if len(req.password) > 256 or "\n" in req.password or "\r" in req.password:
        return "Пароль: до 256 знаков, без переводов строк."
    if req.private_key.strip():
        if len(req.private_key) > 16384 or "PRIVATE KEY" not in req.private_key:
            return "Приватный ключ: вставьте текст файла целиком (от -----BEGIN … PRIVATE KEY----- до -----END … PRIVATE KEY-----)."
        try:
            _load_key(req)
        except (ValueError, asyncssh.KeyImportError, asyncssh.KeyEncryptionError):
            return "Не удалось прочитать приватный ключ: проверьте текст и парольную фразу (если ключ с паролем)."
    if len(req.key_passphrase) > 256 or "\n" in req.key_passphrase:
        return "Парольная фраза ключа указана неверно."
    if not 1 <= req.port <= 65535:
        return "SSH-порт: число от 1 до 65535."
    if not 1 <= req.threads <= 4096:
        return "Потоки: число от 1 до 4096."
    if "\n" in req.sudo_password or len(req.sudo_password) > 256:
        return "Пароль sudo указан неверно."
    if req.tailscale_key and not re.fullmatch(r"tskey-[A-Za-z0-9_-]{8,200}", req.tailscale_key.strip()):
        return "Ключ Tailscale должен выглядеть как tskey-auth-… (без пробелов)."
    if req.coordinator_ts_ip and not ob.TS_IP.match(req.coordinator_ts_ip.strip()):
        return "Адрес координатора в Tailscale должен быть вида 100.x.y.z."
    return None


def _write_event(sid: str, name: str, step: str, title: str, status: str, detail: str) -> None:
    with session_scope() as s:
        s.add(m.Event(level=LEVEL.get(status, "INFO"), component="coordinator", op="onboard", result=status,
                      message=f"{title}: {detail}"[:480],
                      data={"sid": sid, "name": name, "step": step, "title": title, "status": status, "detail": detail[:1500]}))


def _public_key(connector) -> str:
    """Открытая часть ключа координатора (выводится из закрытого, лежащего в секретах)."""
    key = asyncssh.import_private_key(connector.secrets.get(KEY_REF).reveal())
    parts = key.convert_to_public().export_public_key().decode().strip().split()
    return f"{parts[0]} {parts[1]} lc-coordinator"


def _online_jumps(exclude_host: str) -> list:
    """Онлайн-серверы (сначала в Tailscale), через которые можно попробовать SSH-туннель при недоступности адреса напрямую."""
    from lc_coordinator.web.views import _ssh_target

    with session_scope() as s:
        ws = [w for w in s.scalars(select(m.Worker).where(m.Worker.status == "online").order_by(m.Worker.name))
              if w.host not in ("self-enrolled", exclude_host)]
        ws.sort(key=lambda w: (0 if ob.TS_IP.match(w.host) else 1, w.name))
        return [_ssh_target(w) for w in ws]


async def run_onboarding(app, sid: str, user: CurrentUser, ip: str | None, req: OnboardReq, jump_target=None) -> None:
    """Фоновая задача: подготовка сервера → регистрация → установка агента → ожидание первого heartbeat."""
    from lc_coordinator.api import workers as wapi

    st = app.state
    name = req.name.strip()

    async def report(step: str, title: str, status: str, detail: str = "") -> None:
        await asyncio.to_thread(_write_event, sid, name, step, title, status, detail)

    try:
        ts_key = req.tailscale_key.strip() or (st.settings.tailscale_authkey or "").strip() or None
        auto_jumps = [] if jump_target is not None else await asyncio.to_thread(_online_jumps, req.host.strip())
        prep = await ob.prepare_server(
            connector=st.ssh_connector, host=req.host.strip(), port=req.port, user=req.user.strip(), password=req.password or None,
            login_key=_load_key(req) if req.private_key.strip() else None,
            sudo_password=req.sudo_password or None, public_key=_public_key(st.ssh_connector), key_ref=KEY_REF,
            coordinator_url=st.settings.public_url or "", ts_coordinator_ip=(req.coordinator_ts_ip.strip() or st.settings.coordinator_ts_ip),
            tailscale_key=ts_key, name=name, report=report, jump_target=jump_target, auto_jumps=auto_jumps)
        if not prep.ok:
            await report("done", "Итог", "fail", prep.error or "Сервер не удалось подготовить.")
            return

        def register() -> str:
            with session_scope() as s:
                sc = ServerCfg.model_validate({"name": name, "host": prep.host, "ssh_port": req.port, "ssh_user": req.user.strip(),
                                               "ssh_key": KEY_REF, "storage_path": prep.storage_path, "threads": req.threads})
                w, _ = svc.register_server(s, sc, user, ip)
                # если имя сервера уже было в реестре (переустановленная/новая ВМ), токен сбрасываем, чтобы deploy выписал новый
                w.token_hash = None
                return str(w.id)

        worker_id = await asyncio.to_thread(register)
        await report("register", "Регистрация сервера", "ok", f"{name} ({prep.host}) добавлен в реестр.")
        await report("deploy", "Установка агента", "info", "Загружаю агент и ставлю зависимости (до минуты)…")
        fake_request = SimpleNamespace(app=app, client=SimpleNamespace(host=ip), headers={})
        try:
            with session_scope() as s:
                res = await wapi.deploy_agent(uuid.UUID(worker_id), fake_request, 90.0, user, s)
        except HTTPException as e:
            await report("deploy", "Установка агента", "fail", str(e.detail))
            await report("done", "Итог", "fail", f"Сервер добавлен в реестр, но агент не установлен: {e.detail}")
            return
        if not res["ok"]:
            await report("deploy", "Установка агента", "fail", res.get("error") or "ошибка установки")
            await report("done", "Итог", "fail", f"Сервер добавлен, но агент установить не удалось: {res.get('error')}. "
                         "Повторить можно кнопкой «Подключить агента» на странице «Серверы».")
            return
        await report("deploy", "Установка агента", "ok", f"Агент установлен (режим {res.get('mode')}, сборка {res.get('build_id')}).")
        if res["registered"]:
            await report("done", "Итог", "ok" if not prep.warnings else "warn",
                         f"Сервер {name} подключён и работает как агент." + (" Замечания: " + " ".join(prep.warnings) if prep.warnings else ""))
        else:
            hint = " ".join(prep.warnings) or "Подождите минуту; если сервер не появится «на связи», проверьте, что он видит координатор."
            await report("done", "Итог", "warn", f"Агент установлен, но сервер ещё не связался с координатором. {hint}")
    except Exception as e:  # noqa: BLE001
        log.warning("onboarding failed", error=type(e).__name__)
        await report("done", "Итог", "fail", f"Непредвиденная ошибка: {type(e).__name__}")


@router.post("/ui/servers/onboard")
async def ui_onboard(req: OnboardReq, request: Request, background: BackgroundTasks,
                     user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    """Подключить сервер по логину и паролю: проверки и установка идут в фоне, страница прогресса обновляется сама."""
    from lc_coordinator.web.views import _ssh_target, opt_uuid

    bad = _validate(req)
    if bad:
        return _err(bad, 422)
    jump_target = None
    via_name = None
    if req.via_worker.strip():
        try:
            vid = opt_uuid(req.via_worker, "via_worker")
        except HTTPException:
            return _err("Неверный прокси-сервер.", 422)
        jw = s.get(m.Worker, vid) if vid else None
        if jw is None:
            return _err("Выбранный прокси-сервер не найден.", 422)
        jump_target = _ssh_target(jw)
        via_name = jw.name
    sid = pysecrets.token_urlsafe(9)
    audit(s, user=user, action="server.onboard", target_type="worker", ip=_ip(request),
          details={"name": req.name.strip(), "host": req.host.strip(), "user": req.user.strip(), "port": req.port,
                   "auth": "key" if req.private_key.strip() else "password",
                   "tailscale": bool(req.tailscale_key.strip() or request.app.state.settings.tailscale_authkey),
                   "via": via_name})   # без паролей и ключей
    s.commit()
    # первая запись — сразу: страница прогресса открывается раньше, чем завершится вход на сервер (он может занять секунд 15)
    await asyncio.to_thread(_write_event, sid, req.name.strip(), "start", "Запуск", "info",
                            f"Подключаюсь к {req.user.strip()}@{req.host.strip()}:{req.port}"
                            + (f" через {via_name}…" if via_name else "…"))
    background.add_task(run_onboarding, request.app, sid, user, _ip(request), req, jump_target)
    return _ok("Подключение сервера запущено.", redirect=f"/workers/onboard/{sid}")


def _steps(events: list[m.Event]) -> tuple[list[dict], dict | None]:
    """Шаги в порядке появления; у шага остаётся последнее состояние («…» заменяется на ✓/!/✕). Итог — шаг done."""
    order: dict[str, dict] = {}
    final = None
    for e in events:
        d = e.data or {}
        row = {"step": d.get("step"), "title": d.get("title"), "status": d.get("status"), "detail": d.get("detail", "")}
        if row["step"] == "done":
            final = row
        else:
            order[row["step"]] = row
    if len(order) > 1:
        order.pop("start", None)                  # строка «Подключаюсь…» нужна только пока других шагов ещё нет
    return list(order.values()), final


@router.get("/workers/onboard/{sid}", response_class=HTMLResponse)
def onboard_page(request: Request, sid: str, user: CurrentUser = Depends(need(Role.administrator)), s: Session = Depends(get_session)):
    events = list(s.scalars(select(m.Event).where(m.Event.op == "onboard", m.Event.data["sid"].astext == sid).order_by(m.Event.id)))
    if not events:
        raise HTTPException(404, "подключение не найдено")
    steps, final = _steps(events)
    name = (events[0].data or {}).get("name")
    w = s.scalars(select(m.Worker).where(m.Worker.name == name)).first() if final else None
    ctx = {"page": "workers", "tab": "overview", "steps": steps, "final": final, "srv_name": name,
           "worker_id": str(w.id) if w else None}
    if not final:
        ctx.update(refresh=2, refresh_url=f"/workers/onboard/{sid}")          # пока идёт подключение — страница обновляется сама
    resp = render(request, "onboard.html", user, **ctx)
    resp.headers["Cache-Control"] = "no-store"
    return resp


class EnrollCmdReq(BaseModel):
    name: str
    threads: int = 8
    coordinator_url: str = ""
    coordinator_ip: str = ""
    tailscale_key: str = ""


@router.post("/ui/servers/enroll-command", response_class=HTMLResponse)
def ui_enroll_command(req: EnrollCmdReq, request: Request, user: CurrentUser = Depends(need(Role.administrator)),
                      s: Session = Depends(get_session)):
    """Зарегистрировать сервер и выдать одноразовую команду для запуска на самом сервере (когда к нему нет входящего SSH)."""
    name = req.name.strip()
    if not NAME_RE.match(name):
        return _err("Имя: латинские буквы, цифры, точка, дефис и подчёркивание (до 64 знаков).", 422)
    if not 1 <= req.threads <= 4096:
        return _err("Потоки: число от 1 до 4096.", 422)
    st = request.app.state.settings
    url = (req.coordinator_url or st.public_url or "").strip().rstrip("/")
    cu = urlparse(url)
    if cu.scheme not in ("http", "https") or not cu.hostname or any(c.isspace() or c in "'\"\\" for c in url):
        return _err("Укажите корректный адрес координатора (https://…).", 422)
    entered_ts = req.tailscale_key.strip()
    if entered_ts and not re.fullmatch(r"tskey-[A-Za-z0-9_-]{8,200}", entered_ts):
        return _err("Ключ Tailscale должен выглядеть как tskey-auth-… (без пробелов).", 422)
    ts_key = entered_ts or (st.tailscale_authkey or "").strip()
    coord_ip = (req.coordinator_ip or "").strip()
    cname = cu.hostname or "coordinator-tls"
    if not coord_ip and cname == "coordinator-tls":
        coord_ip = (st.coordinator_ts_ip or "").strip()
    if coord_ip and not ob.IP_RE.match(coord_ip):
        return _err("IP координатора указан неверно.", 422)

    sc = ServerCfg.model_validate({"name": name, "host": "self-enrolled", "ssh_port": 22, "ssh_user": "downloader",
                                   "ssh_key": KEY_REF, "storage_path": "/data/videos", "threads": req.threads})
    w, _ = svc.register_server(s, sc, user, _ip(request))
    w.token_hash = None
    tok = issue_enrollment_token(s, w)
    audit(s, user=user, action="server.enroll_command", target_type="worker", target_id=w.id, ip=_ip(request),
          details={"name": name, "coordinator_url": url, "tailscale": bool(ts_key)})
    s.commit()

    is_internal = cname in ("coordinator-tls", "localhost") or bool(ob.IP_RE.match(cname))
    use_ca = 1 if is_internal else 0
    params: dict[str, str | int] = {"coordinator_url": url, "use_ca": use_ca}
    if coord_ip and is_internal:
        params["coordinator_ip"] = coord_ip
    boot_url = f"{url}/api/workers/{w.id}/bootstrap?{urlencode(params)}"
    cport = cu.port or (443 if cu.scheme == "https" else 80)
    resolve_opt = f"--resolve {shlex.quote(f'{cname}:{cport}:{coord_ip}')} " if (coord_ip and is_internal) else ""
    curl_flags = "-fsSLk" if use_ca else "-fsSL"
    fetch_cmd = f"curl {curl_flags} {resolve_opt}-H {shlex.quote(f'Authorization: Bearer {tok}')} {shlex.quote(boot_url)} | sh"
    if ts_key:
        ts_up = f"tailscale up --authkey={shlex.quote(ts_key)} --hostname={shlex.quote(name)} --accept-dns=false"
        cmd = (f"SUDO=''; [ \"$(id -u)\" -eq 0 ] || SUDO=sudo; "
               f"if ! command -v tailscale >/dev/null 2>&1; then $SUDO sh -c {shlex.quote(ob.TS_INSTALL)}; fi && "
               f"($SUDO systemctl enable --now tailscaled >/dev/null 2>&1 || true) && "
               f"($SUDO {ts_up} || $SUDO {ts_up} --reset) && {fetch_cmd}")
    else:
        cmd = fetch_cmd

    resp = render(request, "enroll_command.html", user, page="workers", tab="overview",
                  srv_name=name, worker_id=str(w.id), command=cmd, coord_url=url,
                  coord_ip=coord_ip if is_internal else "", has_ts=bool(ts_key))
    resp.headers["Cache-Control"] = "no-store"
    return resp
