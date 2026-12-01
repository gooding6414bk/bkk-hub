"""08:00~20:00 10분마다: 새 공시를 받아 처음 본 시각을 기록. 관심 종목 위험 공시는 바로 알림."""

from __future__ import annotations

import datetime as dt

from ..timeutil import now_kst
from .common import Ctx, job_lock, send_pending_alerts
from .daily import alert_watch_disclosures, upsert_disclosures


def run(ctx: Ctx, day: dt.date | None = None) -> dict:
    day = day or now_kst().date()
    with job_lock(ctx.store, "dart_poll"):
        rid = ctx.store.start_run("dart_poll", day)
        try:
            known = {r["rcept_no"] for r in ctx.store.query("SELECT rcept_no FROM disclosures WHERE day=?",
                                                           (day.strftime("%Y%m%d"),))}
            items = ctx.dart.list_all(day, day, stop_at=known or None)
            new = upsert_disclosures(ctx, items, day)
            if new:
                ctx.store.write_raw(day, "dart_poll", new)
            alerts = alert_watch_disclosures(ctx, new)
            ctx.store.finish_run(rid, "ok", {"new": len(new), "alerts": alerts})
        except Exception as e:  # noqa: BLE001
            ctx.store.finish_run(rid, "fail", error=str(e))
            raise
        sent = send_pending_alerts(ctx)
        krx = retry_pending_krx(ctx)
        return {"status": "ok", "new": len(new), "alerts": alerts, "sent": sent, "krx_retry": krx}


KRX_RETRY_EVERY = 3300          # 초 (약 55분) — 공시 조회는 10분마다라 1시간에 한 번만


def retry_pending_krx(ctx: Ctx) -> str:
    """KRX 가 전날 시세를 아침 8:30 보다 늦게 올리는 날, 장중에 1시간마다 한 번 더 받아 본다.
    (아침 7:30·8:30 재시도만으로는 그런 날 하루 종일 '대기'로 남았다.) 새 타이머 없이 공시 조회에 얹는다."""
    import time as _time
    from ..timeutil import is_trading_day, now_kst, prev_trading_day
    from . import daily
    now = now_kst()
    if now.hour < 9 or not is_trading_day(now.date()):
        return "skip"
    prev = prev_trading_day(now.date())
    st = ctx.store.latest_item_status("daily", prev)
    if st.get("krx_prices") not in ("pending", "fail"):
        return "ok"
    last = float(ctx.store.meta_get("krx_retry_t") or 0)
    if _time.time() - last < KRX_RETRY_EVERY:
        return "wait"
    ctx.store.meta_set("krx_retry_t", str(_time.time()))
    try:
        r = daily.run(ctx, prev, force=True, only=["krx_prices", "krx_index", "outlook"])
        return str(r.get("status"))
    except Exception as e:  # noqa: BLE001 — 공시 조회 결과를 망치지 않게
        return f"error {type(e).__name__}"
