"""Автоматическое управление пропускной способностью загрузок (раздел 24).

Задание может ограничить суммарную скорость загрузок потолком `bandwidth.limit_mbps` (Мбит/с на все серверы).
Контроллер раз в несколько секунд:
1. при `bandwidth.auto` подстраивает действующий потолок по сигналам сервиса (AIMD): много 429/ошибок — потолок
   умножается на 0,7 (не ниже `min_mbps`), долгое спокойствие при полной загрузке канала — растёт на 10 % до потолка;
2. делит действующий потолок между серверами по принципу max-min fairness: серверу, которому нужно меньше справедливой
   доли (мало загрузок), выделяется чуть больше фактической скорости, остаток достаётся остальным;
3. записывает долю в `job_workers.bandwidth_bps`; агент применяет её как ограничитель байтов/с на загрузках.
Доля меняется только при заметном (> 10 %) отличии, чтобы не гонять версию конфигурации на каждом heartbeat.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from lc_coordinator import models as m
from lc_coordinator.models import AppSetting
from lc_coordinator.services.audit import emit_event
from lc_coordinator.services.desired import refresh_desired
from lc_coordinator.services.workers import db_now

MBIT = 125_000.0          # байт/с в одном Мбит/с
DECREASE, INCREASE = 0.7, 1.10
CALM_S = 30.0
CHANGE_THRESHOLD = 0.10
FLOOR_BPS = 64 * 1024.0    # минимальная доля: сервер не «замораживается» совсем


def fair_shares(cap: float, demands: dict[str, float | None]) -> dict[str, float]:
    """Max-min fairness. demands[w] — потребность в байт/с, None — неограниченная. Сумма долей <= cap."""
    shares = {w: 0.0 for w in demands}
    left = dict(demands)
    remaining = float(cap)
    while left:
        equal = remaining / len(left)
        small = {w: d for w, d in left.items() if d is not None and d <= equal}
        if not small:
            for w in left:
                shares[w] = equal
            break
        for w, d in small.items():
            shares[w] = d
            remaining -= d
            del left[w]
    return shares


def _signals(rows: list[m.Worker]) -> tuple[float, float, float]:
    """(доля 429, доля ошибок, суммарная скорость загрузок байт/с) по последним heartbeat серверов."""
    req = e429 = err = 0
    bps = 0.0
    for w in rows:
        met = ((w.resources or {}).get("metrics") or {})
        req += met.get("window_requests") or 0
        e429 += met.get("window_429") or 0
        err += met.get("window_errors") or 0
        bps += met.get("download_bps") or 0.0
    return (e429 / req if req else 0.0), (err / req if req else 0.0), bps


def _state(s: Session, job_id: int) -> dict:
    row = s.get(AppSetting, f"bw:{job_id}")
    return dict(row.value) if row else {}


def _save(s: Session, job_id: int, st: dict) -> None:
    row = s.get(AppSetting, f"bw:{job_id}")
    if row is None:
        s.add(AppSetting(key=f"bw:{job_id}", value=st))
    else:
        row.value = st


def effective_cap(bw: dict, st: dict, rows: list[m.Worker], now_ts: float) -> tuple[float, dict]:
    """Действующий потолок (байт/с) и обновлённое состояние AIMD."""
    ceiling = float(bw["limit_mbps"]) * MBIT
    if not bw.get("auto"):
        return ceiling, {}
    floor = float(bw.get("min_mbps") or 1.0) * MBIT
    cap = min(ceiling, max(floor, float(st.get("cap") or ceiling)))
    r429, rerr, used = _signals(rows)
    calm_since = float(st.get("calm_since") or now_ts)
    if r429 > 0.05 or rerr > 0.20:
        cap, calm_since = max(floor, cap * DECREASE), now_ts
    elif now_ts - calm_since >= CALM_S and used >= 0.8 * cap and cap < ceiling:
        cap, calm_since = min(ceiling, cap * INCREASE), now_ts
    return cap, {"cap": cap, "calm_since": calm_since}


def evaluate(s: Session, now: datetime | None = None) -> int:
    """Пересчитать доли для всех выполняющихся заданий с потолком; вернуть число изменённых заданий."""
    now = now or db_now(s)
    changed = 0
    for job in s.scalars(select(m.Job).where(m.Job.state.in_(("running", "pausing")))):
        bw = (job.config.get("job", {}) or {}).get("bandwidth") or {}
        links = s.scalars(select(m.JobWorker).where(m.JobWorker.job_id == job.id, m.JobWorker.enabled.is_(True))).all()
        if not bw.get("limit_mbps"):
            if any(l.bandwidth_bps for l in links):                   # потолок сняли
                for l in links:
                    l.bandwidth_bps = None
                changed += 1
                refresh_desired(s, job)
            continue
        workers = {l.worker_id: s.get(m.Worker, l.worker_id) for l in links}
        online = [l for l in links if workers[l.worker_id] and workers[l.worker_id].status == "online"]
        if not online:
            continue
        rows = [workers[l.worker_id] for l in online]
        st_prev = _state(s, job.id)
        cap, st_new = effective_cap(bw, st_prev, rows, now.timestamp())
        demands: dict[str, float | None] = {}
        for l, w in zip(online, rows):
            res = w.resources or {}
            active = len(res.get("active_downloads") or [])
            queued = ((res.get("metrics") or {}).get("download_queue_size") or 0)
            used = ((res.get("metrics") or {}).get("download_bps") or 0.0)
            # потребность ограничивается только у сервера, который заведомо использует меньше своей доли (и отдаёт запас
            # остальным); у простаивающего или упирающегося в долю потребность не ограничена — старт не замедляется
            share_now = l.bandwidth_bps
            if (active or queued) and share_now and 0 < used < 0.6 * share_now:
                demands[str(l.worker_id)] = max(FLOOR_BPS, used * 1.25)
            else:
                demands[str(l.worker_id)] = None
        shares = fair_shares(cap, demands)
        spare = cap - sum(shares.values())
        if spare > 0 and shares:                 # неиспользованный остаток возвращается всем поровну: запас у каждого, сумма = потолок
            shares = {k: v + spare / len(shares) for k, v in shares.items()}
        touched = False
        for l in online:
            new = max(FLOOR_BPS, shares[str(l.worker_id)])
            old = l.bandwidth_bps
            if old is None or abs(new - old) / max(old, 1.0) > CHANGE_THRESHOLD:
                l.bandwidth_bps = new
                touched = True
        prev_cap = float(st_prev.get("cap") or float(bw["limit_mbps"]) * MBIT)
        if st_new and int(st_new["cap"]) != int(prev_cap):
            emit_event(s, op="bandwidth.adjust", job_id=job.id, result="down" if st_new["cap"] < prev_cap else "up",
                       message=f"потолок скорости загрузок: {st_new['cap'] / MBIT:.1f} Мбит/с",
                       data={"cap_mbps": round(st_new["cap"] / MBIT, 2)})
        if st_new:
            _save(s, job.id, st_new)
        if touched:
            changed += 1
            refresh_desired(s, job)
    return changed


def snapshot(s: Session, job: m.Job) -> dict | None:
    """Для интерфейса: потолок, действующий потолок, доли серверов."""
    bw = (job.config.get("job", {}) or {}).get("bandwidth") or {}
    if not bw.get("limit_mbps"):
        return None
    st = _state(s, job.id)
    links = s.execute(select(m.JobWorker, m.Worker.name).join(m.Worker, m.Worker.id == m.JobWorker.worker_id)
                      .where(m.JobWorker.job_id == job.id, m.JobWorker.enabled.is_(True))).all()
    return {"limit_mbps": bw["limit_mbps"], "auto": bool(bw.get("auto")),
            "effective_mbps": round(st["cap"] / MBIT, 2) if st.get("cap") else bw["limit_mbps"],
            "shares": {name: round((l.bandwidth_bps or 0) / MBIT, 2) for l, name in links}}
