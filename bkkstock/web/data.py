"""화면에 보여줄 데이터를 모은다. 무거운 계산은 하지 않고 저장된 결과를 읽는다."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import threading
import time
from functools import lru_cache

import pandas as pd

from ..analysis import flows as flowmod
from ..analysis import forecast as fcmod
from ..analysis import market as marketmod
from ..analysis import newsread
from ..analysis import outlook
from ..analysis.flags import horse_events
from ..analysis.history import _to_num, investor_history, latest_universe, price_history
from ..clients.base import ApiError
from ..config import mask
from ..jobs.common import Ctx
from ..master import stocks_only
from ..timeutil import is_trading_day, now_kst, trading_days_back
from . import charts
from .apis import APIS

ITEM_LABELS = {
    "universe": "종목·시장조치", "krx_prices": "KRX 시세", "krx_index": "지수", "nxt_prices": "NXT 시세",
    "investor": "투자자 수급", "disclosures": "공시", "watch_short_credit": "공매도·신용", "outlook": "참고 점수",
}
UNRECOVERABLE = ["universe", "nxt_prices"]
JOB_LABELS = {"macro": "📊 지표 수집", "dart_poll": "공시 조회", "morning": "아침 작업", "backup": "백업", "backfill": "과거 데이터 채우기",
              "report": "일일 보고", "watchdog": "감시"}


def ref_day(ctx: Ctx) -> dt.date | None:
    return ctx.store.latest_clean_day("prices_krx")


def _outlook_df(ctx: Ctx, day: dt.date | None) -> pd.DataFrame:
    if day is None:
        return pd.DataFrame()
    df = ctx.store.read_clean("outlook", day)
    return df if df is not None else pd.DataFrame()


_search_cache: dict = {"t": 0, "df": None}


def universe_index(ctx: Ctx) -> pd.DataFrame:
    if _search_cache["df"] is not None and time.time() - _search_cache["t"] < 600:
        return _search_cache["df"]
    uni, _ = latest_universe(ctx.store, now_kst().date())
    if uni.empty:
        day = ref_day(ctx)
        p = ctx.store.read_clean("prices_krx", day) if day else None
        if p is not None and not p.empty:
            df = p.reindex(columns=["code", "name", "market"])      # 예전 자료에 market 열이 없어도 깨지지 않게
            df["market"] = df["market"].astype("object").fillna("")
        else:
            df = pd.DataFrame(columns=["code", "name", "market"])
    else:
        df = stocks_only(uni)[["code", "name", "market"]]
    _search_cache.update(t=time.time(), df=df)
    return df


def search(ctx: Ctx, q: str, limit: int = 12) -> list[dict]:
    q = (q or "").strip()
    if not q:
        return []
    df = universe_index(ctx)
    if df.empty:
        return []
    m = df[df["code"].str.startswith(q) | df["name"].str.contains(q, case=False, regex=False)]
    m = m.assign(_exact=(m["name"] == q) | (m["code"] == q)).sort_values(["_exact", "name"], ascending=[False, True])
    return m.head(limit)[["code", "name", "market"]].to_dict("records")


def name_of(ctx: Ctx, code: str) -> str:
    df = universe_index(ctx)
    hit = df[df["code"] == code]
    return str(hit.iloc[0]["name"]) if len(hit) else ""


def _flags(row: dict | None) -> list[dict]:
    if not row:
        return []
    try:
        return json.loads(row.get("flags") or "[]")
    except ValueError:
        return []


# ---------- 현재가 (새로고침할 때 한국투자증권에서 조회만. 주문 없음) ----------
LIVE_TTL = 20            # 초. 20초 안에 다시 열면 받아 둔 값을 쓴다 (호출 수 제한)
LIVE_MAX = 40            # 한 번에 조회할 최대 종목 수
LIVE_BUDGET = 8.0        # 초. 이보다 오래 걸리면 나머지는 종가로 보인다
LIVE_RETRY_UN = 600     # 초. KRX로 바꾼 뒤 10분 지나면 통합 시세를 다시 시도
_live_cache: dict = {}   # code -> (받은 시각 time.time(), 값)
_live_state: dict = {"market": "UN", "j_since": 0.0, "error": None, "error_t": 0.0}
_live_lock = threading.Lock()   # 한 번에 한 요청만 조회 — 새로고침 연타·여러 탭이 같은 종목을 겹쳐 묻지 않게


def _transient(e: ApiError) -> bool:
    """잠깐 생긴 오류(연결·호출 제한·토큰·서버 5xx·게이트웨이 EGW…)인가. 이때는 KRX로 바꾸지 않는다."""
    c = str(e.code)
    return c in ("network", "rate_limit", "not_configured", "token_wait") or c.isdigit() or c.startswith("EGW")


def _quote(out: dict, at: dt.datetime, market: str = "UN") -> dict | None:
    price = _num(out.get("stck_prpr"))
    if not price:
        return None
    return {"price": price, "change_pct": _num(out.get("prdy_ctrt")), "change": _num(out.get("prdy_vrss")),
            "open": _num(out.get("stck_oprc")), "high": _num(out.get("stck_hgpr")), "low": _num(out.get("stck_lwpr")),
            "volume": _num(out.get("acml_vol")), "value": _num(out.get("acml_tr_pbmn")),
            "at": at.strftime("%m/%d %H:%M:%S"), "src": "KRX+넥스트레이드" if market == "UN" else "KRX",
            # 같은 응답에 오는 지표 (추가 호출 없음)
            "per": _num(out.get("per")), "pbr": _num(out.get("pbr")), "eps": _num(out.get("eps")), "bps": _num(out.get("bps")),
            "w52_hi": _num(out.get("w52_hgpr")), "w52_lo": _num(out.get("w52_lwpr")),
            "sector": (out.get("bstp_kor_isnm") or "").strip(), "frgn_rate": _num(out.get("hts_frgn_ehrt")),
            "mktcap_eok": _num(out.get("hts_avls"))}


def live_quotes(ctx: Ctx, codes: list[str]) -> dict:
    """{'quotes': {code: 값}, 'error': 문구 또는 None, 'on': 키가 있는지}.
    통합(KRX+넥스트레이드) 현재가를 먼저 묻고, 통합 시세를 안 준다는 응답일 때만 KRX 현재가로."""
    if ctx.settings.demo or not (ctx.settings.get("KIS_APP_KEY") and ctx.settings.get("KIS_APP_SECRET")):
        return {"quotes": {}, "error": None, "on": False}
    codes = list(dict.fromkeys(codes))[:LIVE_MAX]
    now = time.time()
    quotes = {c: _live_cache[c][1] for c in codes if c in _live_cache and now - _live_cache[c][0] < LIVE_TTL}
    if len(quotes) == len(codes):
        return {"quotes": quotes, "error": _live_state["error"] if now - _live_state["error_t"] < 30 else None, "on": True}
    if not _live_lock.acquire(blocking=False):
        # 다른 요청이 조회 중 — 기다리지 않고 받아 둔 값(조금 지났어도)·종가로 바로 보인다
        for c in codes:
            if c not in quotes and c in _live_cache:
                quotes[c] = _live_cache[c][1]
        return {"quotes": quotes, "error": None, "on": True}
    try:
        return _fetch_live(ctx, codes, quotes, now)
    finally:
        _live_lock.release()


def _fetch_live(ctx: Ctx, codes: list[str], quotes: dict, now: float) -> dict:
    error = None
    # 방금 실패했으면(연결 안 됨 등) 30초 동안은 다시 묻지 않는다 — 화면이 매번 멈추지 않게
    if _live_state["error"] and now - _live_state["error_t"] < 30:
        error = _live_state["error"]
    if _live_state["market"] == "J" and now - _live_state["j_since"] > LIVE_RETRY_UN:
        _live_state["market"] = "UN"
    started = time.monotonic()
    for code in codes:
        if code in quotes:
            continue
        hit = _live_cache.get(code)
        if error or time.monotonic() - started > LIVE_BUDGET:
            if hit:
                quotes[code] = hit[1]     # 조금 지난 값이라도 받은 시각과 함께 보인다
            continue
        market = _live_state["market"]
        try:
            try:
                out = ctx.kis.inquire_price(code, market, quick=True)
            except ApiError as e:
                if market != "UN" or _transient(e):
                    raise
                market = "J"                         # 통합 시세를 안 준다는 응답 → KRX 현재가로 (10분 뒤 다시 통합)
                _live_state.update(market="J", j_since=time.time())
                out = ctx.kis.inquire_price(code, "J", quick=True)
            q = _quote(out, now_kst(), market)
        except ApiError as e:
            error = str(e)
            _live_state.update(error=error, error_t=time.time())
            if hit:
                quotes[code] = hit[1]
            continue
        except Exception as e:  # noqa: BLE001
            error = f"현재가 조회 실패: {type(e).__name__}"
            _live_state.update(error=error, error_t=time.time())
            continue
        if q:
            _live_cache[code] = (time.time(), q)
            quotes[code] = q
    if not error:
        _live_state["error"] = None
    return {"quotes": quotes, "error": error, "on": True}


def watch_rows(ctx: Ctx, meta: dict | None = None) -> list[dict]:
    """meta 를 주면 현재가 상태(live_on, live_error, live_at)를 채운다."""
    day = ref_day(ctx)
    out_df = _outlook_df(ctx, day)
    watch = ctx.store.watchlist()
    missing = [w["code"] for w in watch if out_df.empty or w["code"] not in set(out_df["code"])]
    if missing and day:
        extra = _cached_compute(ctx.store.data_dir.as_posix(), day.isoformat(), tuple(sorted(missing)), _mtime(ctx))
        if extra is not None and not extra.empty:
            out_df = pd.concat([out_df, extra], ignore_index=True) if not out_df.empty else extra
    by_code = {r["code"]: r for r in out_df.to_dict("records")} if not out_df.empty else {}
    prices = ctx.store.read_clean("prices_krx", day) if day else None
    pmap = {}
    if prices is not None and not prices.empty:
        for r in prices.to_dict("records"):
            pmap[str(r.get("code"))] = r
    last_disc = {}
    if watch:
        qs = ",".join("?" * len(watch))
        for r in ctx.store.query(f"SELECT * FROM disclosures WHERE stock_code IN ({qs}) ORDER BY rcept_dt DESC, rcept_no DESC",
                                 [w["code"] for w in watch]):
            last_disc.setdefault(r["stock_code"], r)
    live = live_quotes(ctx, [w["code"] for w in watch]) if watch else {"quotes": {}, "error": None, "on": False}
    if meta is not None:
        ats = sorted(q["at"] for q in live["quotes"].values())
        meta.update(live_on=live["on"], live_error=live["error"], live_at=ats[-1] if ats else None,
                    live_n=len(live["quotes"]), watch_n=len(watch))
    rows = []
    for w in watch:
        o = by_code.get(w["code"])
        p = pmap.get(w["code"], {})
        close = _num(p.get("close"))
        chg = _num(p.get("change_pct"))
        q = live["quotes"].get(w["code"])
        if q:                                   # 현재가가 있으면 그것으로 (손익·큰 하락 판정도 현재가 기준)
            close, chg = q["price"], q["change_pct"]
        pnl = None
        if close and w.get("qty") and w.get("avg_price"):
            pnl = (close - w["avg_price"]) * w["qty"]
        rows.append({
            **w, "close": close, "change_pct": chg, "pnl": pnl,
            "pnl_pct": (close / w["avg_price"] - 1) * 100 if close and w.get("avg_price") else None,
            "score": o.get("score") if o else None, "grade": o.get("grade") if o else "이력 부족",
            "arrow": o.get("arrow") if o else "·", "blocked": bool(o.get("blocked")) if o else False,
            "enough": bool(o.get("enough_history")) if o else False,
            "ret20": o.get("ret20") if o else None, "flags": _flags(o),
            "last_disc": last_disc.get(w["code"]), "live_at": q["at"] if q else None,
            "krx_close": _num(p.get("close")),
            "value_now": close * w["qty"] if close and w.get("qty") else None,
            "pnl_today": (close * w["qty"] * (chg / (100 + chg))) if close and w.get("qty") and chg is not None else None,
        })
    return rows


def _mtime(ctx: Ctx) -> float:
    try:
        return os.path.getmtime(ctx.store.clean_dir / "prices_krx")
    except OSError:
        return 0.0


@lru_cache(maxsize=16)
def _cached_compute(data_dir: str, day: str, codes: tuple, mtime: float):
    from ..store import Store
    return outlook.compute(Store(data_dir), dt.date.fromisoformat(day), list(codes))


@lru_cache(maxsize=4)
def _market_cached(data_dir: str, day: str, mtime: float, ov_mtime: float):
    from ..store import Store
    return marketmod.overview(Store(data_dir), dt.date.fromisoformat(day))


_badge_cache: dict = {"t": 0.0, "v": ("", "")}


def nav_badge(ctx: Ctx) -> tuple[str, str]:
    """설정 메뉴 배지(오류·미설정 개수)와 사이드바 아래 한 줄. 60초 캐시."""
    if time.time() - _badge_cache["t"] < 60:
        return _badge_cache["v"]
    cards = api_cards(ctx)
    bad = sum(1 for a in cards if a["state"] == "fail")
    missing = sum(1 for a in cards if a["state"] == "missing" and not a.get("optional"))
    last = ctx.store.last_run("daily")
    st = last["status"] if last else None
    badge = f"오류 {bad}" if bad else (f"미설정 {missing}" if missing else "")
    status = ("수집 " + {"ok": "정상", "partial": "일부 실패", "fail": "실패", "skipped": "휴장", "pending": "대기",
                       "running": "진행 중"}.get(st, "기록 없음") + (f" · {last['day'][5:]}" if last else ""))
    if st == "fail" and not badge:
        badge = "수집 실패"
    _badge_cache.update(t=time.time(), v=(badge, status))
    return badge, status


def _events(ctx: Ctx) -> list[dict]:
    from ..analysis import macro as macromod
    return macromod.upcoming_events(now_kst().date(), 4)


IND_SUMMARY = ["us_fed", "us_10y", "us_spread", "vix", "dxy", "us_cpi_yoy"]


def _ind_summary(ctx: Ctx) -> list[dict]:
    """홈 '지표 요약' 위젯: 지표 화면 카드 중 몇 개."""
    v = indicators(ctx)
    cards = {c["name"]: c for g in v["groups"] for c in g["cards"]}
    return [cards[n] for n in IND_SUMMARY if n in cards and not cards[n].get("empty")]


def settings_summary(ctx: Ctx) -> dict:
    cards = api_cards(ctx)
    last = ctx.store.last_run("daily")
    return {"api_ok": sum(1 for a in cards if a["state"] == "ok"), "api_bad": [a["name"] for a in cards if a["state"] == "fail"],
            "api_missing": [a["name"] for a in cards if a["state"] == "missing" and not a.get("optional")],
            "last": last, "deploy": deploy_info(ctx), "alerts_off": not ctx.tg.configured, "n_watch": len(ctx.store.watchlist())}


def _safe(fn, ctx):
    try:
        return fn(ctx)
    except Exception:  # noqa: BLE001 — 홈 화면이 지표 때문에 깨지지 않게
        return None


def indicators(ctx: Ctx) -> dict:
    """📊 지표 화면."""
    from ..analysis import macro as macromod
    v = macromod.view(ctx.store, now_kst().date())
    for g in v["groups"]:
        for c in g["cards"]:
            if not c.get("empty"):
                c["spark_svg"] = charts.sparkline(c["spark"], 96, 28, zero=False)
    v["ecos_key"] = ctx.ecos.configured
    return v


def home_market(ctx: Ctx) -> dict:
    """홈 '시장 한눈에' 2열 6칸: 코스피·코스닥(KRX) · 원/달러·국고채 3년·미국채 10년(지표) · EWY(밤사이)."""
    from ..analysis import macro as macromod
    today = now_kst().date()
    mk = market_overview(ctx) or {}
    cells = []
    for ix in mk.get("index", []):
        cells.append({"label": ix["name"], "value": _num(ix.get("close")), "fmt": "idx", "chg": _num(ix.get("change_pct")),
                      "chg_kind": "pct", "when": f"{mk['day']:%m/%d} 종가"})
    try:
        mc = macromod.home_cells(ctx.store, today)
    except Exception:  # noqa: BLE001
        mc = {}
    ov = {o["symbol"]: o for o in mk.get("overseas", [])}
    if "usdkrw" in mc:
        c = mc["usdkrw"]
        cells.append({"label": "원/달러", "value": c["value"], "fmt": "won", "chg": c["chg"], "chg_kind": "pct",
                      "when": f"{c['date']:%m/%d} 기준 · 1개월", "stale": c["stale"]})
    elif "KRW=X" in ov:
        o = ov["KRW=X"]
        cells.append({"label": "원/달러", "value": o["close"], "fmt": "won", "chg": o["change_pct"], "chg_kind": "pct",
                      "when": "밤사이"})
    for name, label in (("kr_3y", "국고채 3년"), ("us_10y", "미국채 10년")):
        if name in mc:
            c = mc[name]
            cells.append({"label": label, "value": c["value"], "fmt": "rate", "chg": c["chg"], "chg_kind": "pp",
                          "when": f"{c['date']:%m/%d} 기준 · 1개월", "stale": c["stale"]})
    if "EWY" in ov:
        o = ov["EWY"]
        cells.append({"label": "EWY (미국 상장 한국)", "value": o["close"], "fmt": "usd", "chg": o["change_pct"],
                      "chg_kind": "pct", "when": f"{o['date']} 밤사이"})
    soon = [e for e in macromod.upcoming_events(today, 3) if e["dday"] <= 3]
    return {"cells": cells, "soon": soon, "day": mk.get("day")}


def market_overview(ctx: Ctx) -> dict | None:
    day = ref_day(ctx)
    if not day:
        return None
    try:
        return _market_cached(ctx.store.data_dir.as_posix(), day.isoformat(), _mtime(ctx), _overseas_mtime(ctx))
    except Exception:  # noqa: BLE001
        return None


RISK_DISC_TAGS = ("희석", "부실", "매도압력", "소송", "계약해지", "영업위험", "상폐우려")


def risk_items(ctx: Ctx, rows: list[dict], limit: int = 12) -> dict:
    """대시보드 맨 위 '오늘 내 종목에서 볼 것'. 위험한 것부터 정렬한 뒤 자른다 (예전에는 종목 순서대로 쌓아
    12줄에서 잘라서 뒤쪽 보유 종목의 ⛔가 안 보일 수 있었다). 매수 신호처럼 읽히는 줄(연속 순매수 🟢,
    밤사이 예상 시초가 🌙, 하루 +5% 📈)은 넣지 않는다."""
    items: list[dict] = []
    since7 = (now_kst().date() - dt.timedelta(days=7)).strftime("%Y%m%d")
    since3 = (now_kst().date() - dt.timedelta(days=3)).strftime("%Y%m%d")
    for w in rows:
        own = w.get("kind") == "보유"
        base = {"code": w["code"], "name": w.get("name") or w["code"], "own": own}
        for f in w.get("flags") or []:
            if f["level"] == "block":
                items.append(dict(base, sev=0, icon="⛔", kind=f["kind"],
                                  text=("추가 매수 금지 · 보유분 점검 — " if own else "") + f["text"]))
            elif f["level"] == "warn":
                items.append(dict(base, sev=2, icon="⚠", kind=f["kind"], text=f["text"]))
        discs = ctx.store.query("SELECT rcept_no, report_nm, tags, rcept_dt FROM disclosures WHERE stock_code=? AND rcept_dt>=? "
                                "ORDER BY rcept_dt DESC, rcept_no DESC", (w["code"], since7))
        for d in discs:
            tags = [t for t in (d["tags"] or "").split(",") if t]
            risky = [t for t in tags if t in RISK_DISC_TAGS]
            url = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={d['rcept_no']}"
            if risky:
                items.append(dict(base, sev=1, icon="🚨", kind="/".join(risky), text=d["report_nm"], url=url,
                                  when=f"{d['rcept_dt'][4:6]}/{d['rcept_dt'][6:]}"))
            elif own and d["rcept_dt"] >= since3:
                items.append(dict(base, sev=4, icon="📄", kind="공시", text=d["report_nm"], url=url,
                                  when=f"{d['rcept_dt'][4:6]}/{d['rcept_dt'][6:]}"))
        if own and w.get("change_pct") is not None and w["change_pct"] <= -5:
            items.append(dict(base, sev=3, icon="📉", kind="큰 하락", text=f"하루 {w['change_pct']:+.1f}% — 손실 점검"))
    items.sort(key=lambda x: (x["sev"], not x["own"]))
    return {"rows": items[:limit], "more": max(0, len(items) - limit)}


def data_state(ctx: Ctx, day: dt.date | None) -> dict:
    """'자료 없음'과 '위험 없음'을 구분한다. 수집이 멈추면 '최근 n일 없음'이 '안심'으로 읽히면 안 된다."""
    if day is None:
        return {"state": "none", "text": "아직 시세 자료가 없습니다 (첫 수집 전) — 위험 판정을 할 수 없습니다."}
    lag = len([d for d in trading_days_back(now_kst().date(), 8) if d > day])
    # KRX는 그날 시세를 다음 영업일 아침에 올린다 → 평소 1~2거래일 늦은 것이 정상
    if lag >= 3:
        return {"state": "stale", "text": f"기준일 {day:%m/%d} — {lag}거래일 전 자료입니다. 수집이 멈췄는지 운영 탭을 확인하세요."}
    return {"state": "ok", "text": f"기준일 {day:%m/%d}"}


def dashboard(ctx: Ctx) -> dict:
    day = ref_day(ctx)
    today = now_kst().date()
    last = ctx.store.last_run("daily")
    latest = ctx.store.latest_item_status("daily", dt.date.fromisoformat(last["day"])) if last else {}
    summary = json.loads(last["summary"] or "{}") if last else {}
    items = [{"item": k, "label": v, "status": latest.get(k), "count": (summary.get(k) or {}).get("count"),
              "message": (summary.get(k) or {}).get("message", "")} for k, v in ITEM_LABELS.items()]
    polls = ctx.store.query("SELECT * FROM job_runs WHERE job='dart_poll' ORDER BY id DESC LIMIT 1")
    out_df = _outlook_df(ctx, day)
    horses, material = [], []
    if not out_df.empty:
        for r in out_df.to_dict("records"):
            for f in _flags(r):
                if f["kind"] == "경주마":
                    horses.append({**r, "flag": f})
                elif f["kind"] == "재료급등" and f["level"] == "warn":
                    material.append({**r, "flag": f})
        horses.sort(key=lambda r: r["flag"].get("since", ""), reverse=True)
        material.sort(key=lambda r: r["flag"].get("since", ""), reverse=True)
    risky = ctx.store.query(
        """SELECT * FROM disclosures WHERE tags != '' AND (tags LIKE '%희석%' OR tags LIKE '%부실%' OR tags LIKE '%매도압력%')
           AND stock_code != '' ORDER BY first_seen_at DESC LIMIT 15""")
    apis = api_cards(ctx)
    live: dict = {}
    watch = watch_rows(ctx, live)
    own = [w for w in watch if w.get("kind") == "보유" and w.get("value_now")]
    totals = None
    if own:
        totals = {"value": sum(w["value_now"] for w in own),
                  "pnl": sum(w["pnl"] for w in own if w.get("pnl") is not None),
                  "pnl_today": sum(w["pnl_today"] for w in own if w.get("pnl_today") is not None)}
        # 수익률은 평균 단가를 넣은 종목만으로 (단가 없는 종목을 넣으면 손익 0·원가만 커져 수익률이 낮게 나옴)
        priced = [w for w in own if w.get("pnl") is not None]
        cost = sum(w["value_now"] - w["pnl"] for w in priced)
        totals["pnl_pct"] = sum(w["pnl"] for w in priced) / cost * 100 if cost else None
        totals["no_cost"] = len(own) - len(priced)
    unsent = ctx.store.query("SELECT COUNT(*) AS n FROM alerts WHERE sent=0")[0]["n"]
    issues = [it for it in items if it["status"] in ("fail", "warn")]
    return {
        "market": market_overview(ctx), "totals": totals, "risk": risk_items(ctx, watch),
        "data": data_state(ctx, day), "alerts_off": not ctx.tg.configured, "unsent": unsent, "issues": issues,
        "day": day, "today": today, "trading_today": is_trading_day(today), "last_run": last, "item_status": items,
        "last_poll": polls[0] if polls else None, "watch": watch, "horses": horses[:15],
        "material": material[:10], "risky_disclosures": risky,
        "alerts": ctx.store.query("SELECT * FROM alerts ORDER BY id DESC LIMIT 8"),
        "api_ok": sum(1 for a in apis if a["state"] == "ok"),
        "api_bad": sum(1 for a in apis if a["state"] == "fail"),
        "api_missing": sum(1 for a in apis if a["state"] == "missing" and not a.get("optional")),
        "n_scored": len(out_df), "live": live, "home_market": _safe(home_market, ctx),
        "events": _safe(_events, ctx) or [],
        "ind": _safe(_ind_summary, ctx),
    }


def _outlook_mtime(ctx: Ctx) -> float:
    try:
        return os.path.getmtime(ctx.store.clean_dir / "outlook")
    except OSError:
        return 0.0


@lru_cache(maxsize=1)      # 검증은 몇백 일치 시세를 읽는다 — 자료가 바뀔 때만 다시 계산
def _verify_cached(data_dir: str, mtime: float, o_mtime: float):
    from ..store import Store
    return outlook.verify(Store(data_dir))


@lru_cache(maxsize=1)
def _avoid_cached(data_dir: str, mtime: float, o_mtime: float):
    from ..store import Store
    try:
        return outlook.avoid_scorecard(Store(data_dir))
    except Exception:  # noqa: BLE001
        return {"status": "insufficient", "kinds": []}


def _overseas_mtime(ctx: Ctx) -> float:
    try:
        return os.path.getmtime(ctx.store.clean_dir / "overseas")
    except OSError:
        return 0.0


@lru_cache(maxsize=1)      # 전 종목 묶음이라 수백 MB — 하나만 들고 있는다 (웹 메모리 상한 900MB)
def _fc_context(data_dir: str, day: str, mtime: float, ov_mtime: float):
    from ..store import Store
    return fcmod.build_context(Store(data_dir), dt.date.fromisoformat(day))


def _malloc_trim() -> None:
    """큰 표를 버린 뒤 메모리를 운영체제에 돌려준다 (glibc). 안 되는 환경이면 그냥 넘어간다."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa: BLE001
        pass


_fc_key: dict = {"k": None}


def fc_context(ctx: Ctx):
    day = ref_day(ctx)
    if not day:
        return None
    key = (ctx.store.data_dir.as_posix(), day.isoformat(), _mtime(ctx), _overseas_mtime(ctx))
    if _fc_key["k"] != key:              # 새로 만들기 전에 옛 묶음을 먼저 버린다 (두 개가 동시에 메모리에 있지 않게)
        _fc_context.cache_clear()
        _forecast_cached.cache_clear()
        _malloc_trim()
        _fc_key["k"] = key
    return _fc_context(*key)


@lru_cache(maxsize=64)
def _forecast_cached(data_dir: str, day: str, mtime: float, ov_mtime: float, code: str, hour: int):
    c = _fc_context(data_dir, day, mtime, ov_mtime)
    return fcmod.forecast(c, code) if c else None


def forecast_for(ctx: Ctx, code: str) -> dict | None:
    day = ref_day(ctx)
    if not day:
        return None
    try:
        if fc_context(ctx) is None:
            return None
        return _forecast_cached(ctx.store.data_dir.as_posix(), day.isoformat(), _mtime(ctx), _overseas_mtime(ctx),
                                code, now_kst().hour)
    except Exception:  # noqa: BLE001 — 예측가가 실패해도 화면은 뜬다
        return None


def _index_series(ctx: Ctx, days: list, name: str) -> dict:
    out = {}
    for d in days:
        df = ctx.store.read_clean("index", d)
        if df is None or df.empty or "name" not in df:
            continue
        hit = df[df["name"].astype(str) == name]
        if not hit.empty:
            try:
                out[d] = float(str(hit.iloc[0]["close"]).replace(",", ""))
            except (TypeError, ValueError):
                pass
    return out


def stock_detail(ctx: Ctx, code: str) -> dict:
    day = ref_day(ctx)
    name = name_of(ctx, code)
    out_df = _outlook_df(ctx, day)
    o = None
    if not out_df.empty and code in set(out_df["code"]):
        o = out_df[out_df["code"] == code].iloc[0].to_dict()
    elif day:
        extra = _cached_compute(ctx.store.data_dir.as_posix(), day.isoformat(), (code,), _mtime(ctx))
        if extra is not None and not extra.empty:
            o = extra.iloc[0].to_dict()
    hist = price_history(ctx.store, day, 120, codes=[code]) if day else pd.DataFrame()
    h = hist[hist["code"] == code].sort_values("date") if not hist.empty else pd.DataFrame()
    chart = rel_chart = ""
    vp = None
    last_px = {}
    market = ""
    stats = {k: None for k in ("ret5", "ret20", "ret60", "vol20", "hi", "lo", "from_hi", "days", "value_x")}
    if not h.empty:
        name = name or str(h.iloc[-1].get("name") or "")
        market = str(h.iloc[-1].get("market") or "")
        ev = horse_events(h)
        dates = list(h["date"])
        marks = [dates.index(d) for d in ev["date"] if d in dates] if not ev.empty else []
        num = lambda col: [(_num(v)) for v in h[col]] if col in h else [None] * len(h)  # noqa: E731
        from ..analysis import volprofile
        vp = volprofile.profile(num("high"), num("low"), num("close"), num("volume"))
        chart = charts.candle_chart([d.isoformat() for d in dates], num("open"), num("high"), num("low"), num("close"),
                                    list(h["value"].fillna(0)), list(pd.to_numeric(h["nxt_value"], errors="coerce").fillna(0)),
                                    marks=marks, band=(vp["lo"], vp["hi"]) if vp else None)
        # 지수 대비 상대 성과 (처음 = 100)
        idx_name = "코스닥" if market.upper().startswith("KOSDAQ") or market == "코스닥" else "코스피"
        idx = _index_series(ctx, dates, idx_name)
        closes = num("close")
        if closes and closes[0]:
            base_i = next((idx[d] for d in dates if d in idx), None)
            s_stock = [c / closes[0] * 100 if c else None for c in closes]
            s_idx = [(idx[d] / base_i * 100) if (d in idx and base_i) else None for d in dates]
            series = [(name or code, s_stock, "s1")]
            if any(v is not None for v in s_idx):
                series.append((idx_name, s_idx, "s2"))
            rel_chart = charts.multi_line(series, [d.isoformat() for d in dates], zero=100, fmt=lambda v: f"{v:,.0f}")
        lr = h.iloc[-1]
        last_px = {"close": _num(lr.get("close")), "change_pct": _num(lr.get("change_pct")), "date": lr["date"],
                   "value": _num(lr.get("total_value")), "nxt_share": _share(lr), "mktcap": _num(lr.get("mktcap"))}
        c_ser = pd.Series(closes, dtype=float)
        rets = c_ser.pct_change(fill_method=None)
        for k in (5, 20, 60):
            if len(c_ser) > k and c_ser.iloc[-k - 1]:
                stats[f"ret{k}"] = (c_ser.iloc[-1] / c_ser.iloc[-k - 1] - 1) * 100
        if len(rets.dropna()) >= 10:
            stats["vol20"] = float(rets.tail(20).std() * 100)
        stats["hi"] = float(c_ser.max())
        stats["lo"] = float(c_ser.min())
        stats["from_hi"] = (c_ser.iloc[-1] / c_ser.max() - 1) * 100
        stats["days"] = len(c_ser)
        v20 = h["total_value"].tail(20).mean() if "total_value" in h else None
        stats["value_x"] = float(h["total_value"].iloc[-1] / v20) if v20 else None
    inv = investor_history(ctx.store, day, 60, codes=[code]) if day else pd.DataFrame()
    flow = None
    flow_chart = ""
    if not inv.empty:
        iv = inv[inv["code"] == code]
        if len(iv):
            flow = flowmod.breakdown(iv, h if not h.empty else None)
            if flow and flow.get("cum"):
                series = [(k, [v / 1e8 for v in vals], cls) for (k, vals), cls in zip(flow["cum"].items(), ("s1", "s2", "s3"))]
                flow_chart = charts.multi_line(series, flow["dates"], zero=0, fmt=lambda v: f"{v:,.0f}", unit="억")
    sc = _short_credit(ctx, day, code)
    discs = ctx.store.query("SELECT * FROM disclosures WHERE stock_code=? ORDER BY rcept_dt DESC, rcept_no DESC LIMIT 40", (code,))
    disc_sum = newsread.disclosure_summary(discs)
    hist_scores = []
    for d in ctx.store.clean_days("outlook")[-40:]:
        df = ctx.store.read_clean("outlook", d, columns=["code", "score"], codes=[code])
        if df is not None and len(df):
            hist_scores.append(float(df.iloc[0]["score"]))
    comps = []
    if o:
        comps = charts.bars_pm([(outlook.EXPLAIN[k], float(o.get(k) or 0)) for k in
                                ("reversal", "lottery", "lowvol", "flow", "flag_penalty")], 20)
    watch = {w["code"]: w for w in ctx.store.watchlist()}.get(code)
    flags = _flags(o)
    blocked = bool(o and o.get("blocked"))
    fc = forecast_for(ctx, code)
    fc_state = "none" if not fc else "blocked" if blocked else "ok"
    if fc and fc_state == "ok":
        now = now_kst()
        tgt = fc["target"]
        # 예측 대상일 장이 이미 열렸으면(저녁에 보면 '이미 끝난 오늘 장') 숫자를 보이지 않는다
        if now.date() > tgt or (now.date() == tgt and now.hour >= 9):
            fc_state = "stale"
        elif fc.get("beta_n", 0) < 15:
            fc_state = "thin"
    risk_disc = next((x for x in discs if any(t in (x.get("tags") or "") for t in RISK_DISC_TAGS)), None)
    for x in discs:   # 설치 전 백필로 채운 공시는 '처음 본 시각'이 접수일보다 늦다 → 시각 분석에 쓰지 않는다
        x["backfill"] = bool(x.get("first_seen_at") and x["first_seen_at"][:10].replace("-", "") > _next_day(x.get("rcept_dt")))
    chg_won = None
    if last_px.get("close") and last_px.get("change_pct") is not None:
        c = last_px["close"]
        chg_won = c - c / (1 + last_px["change_pct"] / 100)
    live = live_quotes(ctx, [code])
    q = live["quotes"].get(code)
    if q:
        chg_won = q["change"]
    ind = _indicator_line(ctx, code, day, q, last_px)
    return {"code": code, "name": name, "day": day, "o": o, "flags": flags, "blocked": blocked,
            "block_flags": [f for f in flags if f["level"] == "block"], "warn_flags": [f for f in flags if f["level"] == "warn"],
            "risk_disc": risk_disc, "fc_state": fc_state, "chg_won": chg_won,
            "spark_first": hist_scores[0] if hist_scores else None, "spark_last": hist_scores[-1] if hist_scores else None,
            "chart": chart, "rel_chart": rel_chart,
            "px": last_px, "stats": stats, "market": market, "flow": flow, "flow_chart": flow_chart, "sc": sc,
            "discs": discs[:25], "disc_sum": disc_sum, "disc_bar": charts.tone_bar(disc_sum["ratio"]),
            "score_spark": charts.sparkline(hist_scores, 160, 36), "n_score_days": len(hist_scores), "comps": comps,
            "watch": watch, "model": outlook.MODEL_VERSION, "fc": fc, "fc_model": fcmod.MODEL_VERSION,
            "live": q, "live_on": live["on"], "live_error": live["error"], "ind": ind, "peers": peers_for(ctx, code), "vp": vp}


SCHEDULE_TAGS = (("주주총회", "주총"), ("배당", "배당"), ("유상증자", "증자"), ("무상증자", "증자"), ("보호예수", "보호예수"),
                 ("전환사채", "CB"), ("신주인수권", "BW"), ("영업(잠정)실적", "실적"), ("잠정실적", "실적"),
                 ("분기보고서", "실적"), ("반기보고서", "실적"), ("사업보고서", "실적"), ("기업설명회", "IR"),
                 ("주식분할", "액면"), ("주식병합", "액면"), ("자기주식", "자사주"))


def stock_calendar(ctx: Ctx) -> dict:
    """📈 주식 > 일정: 시장 일정 + 정기보고서 법정 마감(12월 결산 기준) + 내 종목 최근 60일 일정성 공시."""
    from ..analysis import macro as macromod
    today = now_kst().date()
    events = macromod.upcoming_events(today, 6)
    deadlines = []
    for m, d, label in ((3, 31, "사업보고서 (작년 1년 실적·배당)"), (5, 15, "1분기 보고서"), (8, 14, "반기 보고서"), (11, 14, "3분기 보고서")):
        for y in (today.year, today.year + 1):
            dd = dt.date(y, m, d)
            if dd >= today:
                deadlines.append({"date": dd, "label": label, "dday": (dd - today).days})
                break
    deadlines.sort(key=lambda x: x["date"])
    watch = ctx.store.watchlist()
    names = {w["code"]: w["name"] or w["code"] for w in watch}
    items = []
    if watch:
        since = (today - dt.timedelta(days=60)).strftime("%Y%m%d")
        qs = ",".join("?" * len(watch))
        for r in ctx.store.query(f"SELECT stock_code, report_nm, rcept_no, rcept_dt FROM disclosures WHERE stock_code IN ({qs}) "
                                 f"AND rcept_dt>=? ORDER BY rcept_dt DESC", [w["code"] for w in watch] + [since]):
            tag = next((t for word, t in SCHEDULE_TAGS if word in (r["report_nm"] or "")), None)
            if tag:
                items.append({**r, "tag": tag, "name": names.get(r["stock_code"], r["stock_code"])})
    return {"today": today, "events": events, "deadlines": deadlines[:4], "rows": items[:40], "n_watch": len(watch)}


def _indicator_line(ctx: Ctx, code: str, day, q: dict | None, last_px: dict) -> dict:
    """요약 지표 한 줄: 한국투자증권 현재가 응답의 PER·PBR·52주·업종·외국인 소진율. 없으면 KRX 시세로 52주만."""
    out = {"per": None, "pbr": None, "w52_hi": None, "w52_lo": None, "sector": "", "frgn_rate": None,
           "mktcap": last_px.get("mktcap"), "src": "KRX"}
    if q:
        out.update({k: q.get(k) for k in ("per", "pbr", "w52_hi", "w52_lo", "frgn_rate")}, sector=q.get("sector") or "",
                   src="한국투자증권")
        if q.get("mktcap_eok"):
            out["mktcap"] = q["mktcap_eok"] * 1e8
    if (out["w52_hi"] is None or out["w52_lo"] is None) and day:
        h = price_history(ctx.store, day, 250, codes=[code])
        if not h.empty:
            c = pd.to_numeric(h["close"], errors="coerce").dropna()
            if len(c) >= 20:
                out.update(w52_hi=float(c.max()), w52_lo=float(c.min()), w52_days=len(c))
    price = (q or {}).get("price") or last_px.get("close")
    if price and out["w52_hi"] and out["w52_lo"] and out["w52_hi"] > out["w52_lo"]:
        out["w52_pos"] = (price - out["w52_lo"]) / (out["w52_hi"] - out["w52_lo"]) * 100
    return out


def _next_day(ymd: str | None) -> str:
    try:
        d = dt.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:8])) + dt.timedelta(days=1)
        return d.strftime("%Y%m%d")
    except (TypeError, ValueError):
        return "99999999"


def _short_credit(ctx: Ctx, day, code: str) -> dict:
    if not day:
        return {}
    days = trading_days_back(day, 60)
    frames = {}
    for t in ("short", "credit"):
        df = ctx.store.read_range(t, days)
        frames[t] = df[df["code"].astype(str) == code] if not df.empty and "code" in df else None
    return flowmod.short_credit(frames["short"], frames["credit"])


def news(ctx: Ctx, code: str, force: bool = False) -> dict:
    rows = ctx.store.query("SELECT * FROM news_cache WHERE code=?", (code,))
    if rows and not force:
        age = now_kst() - dt.datetime.fromisoformat(rows[0]["fetched_at"])
        if age < dt.timedelta(minutes=30):
            return _with_summary({"items": json.loads(rows[0]["items"]), "fetched_at": rows[0]["fetched_at"],
                                  "source": ctx.news.source}, name_of(ctx, code))
    if ctx.settings.demo:
        return _with_summary({"items": _demo_news(name_of(ctx, code) or code), "fetched_at": now_kst().isoformat(timespec="seconds"),
                              "source": "demo"}, name_of(ctx, code))
    name = name_of(ctx, code) or code
    try:
        items = ctx.news.search(f"{name} 주가" if ctx.news.source == "google_rss" else name, 15)
    except ApiError:
        return {"items": [], "error": "뉴스를 지금 못 받았습니다. 잠시 뒤 '새로 받기'를 눌러 보세요.", "source": ctx.news.source}
    from ..timeutil import iso_kst
    with ctx.store.db() as con:
        con.execute("INSERT OR REPLACE INTO news_cache(code, fetched_at, items) VALUES (?,?,?)",
                    (code, iso_kst(), json.dumps(items, ensure_ascii=False)))
    return _with_summary({"items": items, "fetched_at": iso_kst(), "source": ctx.news.source}, name)


def _with_summary(d: dict, subject: str = "") -> dict:
    sm = newsread.summarize(d.get("items") or [], subject)
    d["items"] = sm.pop("items")
    d["summary"] = sm
    d["bar"] = charts.tone_bar(sm["ratio"])
    return d


def _demo_news(name: str) -> list[dict]:
    base = [("{n}, 2분기 최대 실적…영업이익 컨센서스 상회", "샘플경제"), ("{n} 대규모 공급계약 체결", "샘플일보"),
            ("{n} 공급계약 체결 소식에 강세", "샘플투데이"), ("{n}, 운영자금 마련 위해 유상증자 결정", "샘플뉴스"),
            ("증권가 \"{n} 목표주가 상향\"", "샘플리서치"), ("{n} 관련 소송 1심 결과 주목", "샘플법률"),
            ("{n} 신제품 공개 행사", "샘플테크"), ("외국인 순매도에 {n} 약세", "샘플마켓")]
    now = now_kst()
    return [{"title": t.format(n=name), "link": "#", "published": (now - dt.timedelta(hours=i * 7)).isoformat(timespec="minutes"),
             "source": src} for i, (t, src) in enumerate(base)]


def api_cards(ctx: Ctx) -> list[dict]:
    st = ctx.store.api_status()
    cards = []
    for a in APIS:
        keys = [{"name": k, "label": lbl, "set": bool(ctx.settings.get(k)), "masked": mask(ctx.settings.get(k))}
                for k, lbl in a["keys"]]
        required = [k for k in keys if "선택" not in k["label"]]
        statuses = [st.get(i) for i in a["status_ids"] if st.get(i)]
        last_ok = max((s.get("last_ok_at") or "" for s in statuses), default="")
        last_fail = max((s.get("last_fail_at") or "" for s in statuses), default="")
        err = ""
        for s in statuses:
            if (s.get("last_fail_at") or "") == last_fail:
                err = s.get("last_error") or ""
        calls = sum((s.get("calls_today") or 0) for s in statuses if s.get("calls_day") == now_kst().date().isoformat())
        if not a.get("public") and required and not all(k["set"] for k in required) and a["id"] != "news":
            state = "missing"
        elif last_fail and last_fail > last_ok:
            state = "fail"
        elif last_ok:
            state = "ok"
        else:
            state = "unknown"
        extra = []
        if a["id"] == "kis":
            ti = ctx.kis.token_info()
            if ti:
                extra.append(f"접근 토큰 만료 {ti['expires_at'][:16].replace('T', ' ')}")
        if a["id"] == "krx":
            note = (st.get("krx") or {}).get("note")
            if note:
                extra.append("인증 방식: " + ("헤더" if note == "auth=header" else "쿼리 파라미터"))
        if a["id"] == "news":
            extra.append("현재 사용: " + ("네이버 검색 API" if ctx.news.source == "naver" else "구글 뉴스 RSS (키 불필요)"))
        cards.append({**a, "key_list": keys, "state": state, "last_ok": last_ok, "last_fail": last_fail,
                      "error": err, "calls_today": calls, "extra": extra})
    return cards


def ops(ctx: Ctx) -> dict:
    runs = ctx.store.query("SELECT * FROM job_runs WHERE job='daily' ORDER BY id DESC LIMIT 40")
    days: dict[str, dict] = {}
    for r in reversed(runs):
        days.setdefault(r["day"], {"day": r["day"], "runs": 0})
        days[r["day"]]["runs"] += 1
        days[r["day"]]["status"] = r["status"]
        days[r["day"]]["finished_at"] = r["finished_at"]
    table = []
    for d in sorted(days, reverse=True)[:12]:
        latest = ctx.store.latest_item_status("daily", dt.date.fromisoformat(d))
        table.append({**days[d], "items": latest})
    streaks = {}
    today = now_kst().date()
    for item in UNRECOVERABLE:
        n = 0
        for d in reversed(trading_days_back(today, 120)):
            if d == today and now_kst().hour < 21:
                continue
            if ctx.store.latest_item_status("daily", d).get(item) == "ok":
                n += 1
            else:
                break
        streaks[item] = n
    du = shutil.disk_usage(ctx.store.data_dir)
    backups = sorted((p.name, p.stat().st_size) for p in ctx.store.backup_dir.iterdir()) if ctx.store.backup_dir.exists() else []
    other = ctx.store.query("SELECT job, MAX(finished_at) AS at, status FROM job_runs WHERE job != 'daily' GROUP BY job")
    for r in other:
        r["label"] = JOB_LABELS.get(r["job"], r["job"])
    first_week = ""
    fw = ctx.store.data_dir / "first_week.txt"
    if fw.exists():
        first_week = fw.read_text(encoding="utf-8")
    return {"table": table, "labels": ITEM_LABELS, "streaks": streaks, "disk": du, "data_size": _dir_size(ctx.store.data_dir),
            "backups": backups[-10:], "other": other, "login": ctx.store.login_fail_summary(time.time() - 86400), "verify": _verify_cached(ctx.store.data_dir.as_posix(), _mtime(ctx), _outlook_mtime(ctx)),
            "avoid": _avoid_cached(ctx.store.data_dir.as_posix(), _mtime(ctx), _outlook_mtime(ctx)), "first_week": first_week,
            "fc_live": fcmod.live_record(ctx.store), "fc_model": fcmod.MODEL_VERSION,
            "remote_backup": bool(ctx.settings.get("BACKUP_CMD")), "deploy": deploy_info(ctx),
            "schedule_gap": _schedule_gap()}


def _schedule_gap():
    from ..analysis import macro as macromod
    return macromod.schedule_gap(now_kst().date())


DEPLOY_RESULTS = {"current": "최신", "updated": "방금 업데이트", "busy": "작업 중이라 미룸", "bad_commit": "전에 실패한 커밋이라 건너뜀",
                  "manual": "서버에서 직접 반영할 변경 있음 (deploy/manual-update.sh)", "test_fail": "시험 실패로 받지 않음",
                  "test_timeout": "시험 시간 초과 — 다음에 다시", "local_changes": "서버에 고친 파일이 있어 못 받음",
                  "rollback": "보드가 안 떠서 되돌림", "fetch_fail": "저장소에 연결 못 함"}


def deploy_info(ctx: Ctx) -> dict:
    """운영 화면용: 지금 돌고 있는 커밋과 자동 업데이트 상태. (공개 healthz 에는 커밋을 넣지 않는다)"""
    import subprocess
    from ..jobs.watchdog import deploy_stale, deploy_state
    from .. import __file__ as pkg_file
    head = ""
    try:
        r = subprocess.run(["git", "log", "-1", "--format=%h %cd %s", "--date=format:%m/%d %H:%M"],
                           cwd=os.path.dirname(os.path.dirname(pkg_file)), capture_output=True, text=True, timeout=5)
        head = r.stdout.strip()[:120] if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        pass
    st = deploy_state(ctx.store.data_dir)
    at = ""
    try:
        at = dt.datetime.fromtimestamp(float(st.get("at") or 0), now_kst().tzinfo).strftime("%m/%d %H:%M") if st.get("at") else ""
    except ValueError:
        pass
    return {"head": head, "result": DEPLOY_RESULTS.get(st.get("result", ""), st.get("result", "")), "at": at,
            "stale": deploy_stale(st, time.time()), "installed": bool(st)}


_size_cache = {"t": 0, "v": 0}


def _dir_size(p) -> int:
    if time.time() - _size_cache["t"] < 600:
        return _size_cache["v"]
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    _size_cache.update(t=time.time(), v=total)
    return total


def _num(v):
    try:
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None


def _share(row) -> float | None:
    tv = _num(row.get("total_value"))
    nv = _num(row.get("nxt_value"))
    if tv and nv:
        return nv / tv * 100
    return None


def gibalhae_summary() -> dict | None:
    """대시보드의 기발해 카드: 최근 날짜 상태와 할 일."""
    try:
        from pipeline import keys as gkeys
        from pipeline import webui as gweb
        from pipeline import common as gc
    except Exception:  # noqa: BLE001
        return None
    try:
        days = [gweb._day_row(d) for d in list(reversed(gc.list_days()))[:6]]
        kp = gkeys.public()
    except Exception as e:  # noqa: BLE001
        return {"error": str(e), "days": [], "todo": [], "keys_missing": []}
    todo = []
    for d in days:
        s, b = d.get("shorts") or {}, d.get("blog") or {}
        if s.get("status") == "draft" or b.get("status") == "draft":
            todo.append(f"{d['date']} 승인 대기")
        elif s.get("status") == "approved":
            todo.append(f"{d['date']} 영상 만들기 대기")
        elif s.get("status") == "built" and not s.get("youtube"):
            todo.append(f"{d['date']} 유튜브 올리기 대기")
        if b.get("status") in ("approved", "built") and not b.get("url"):
            todo.append(f"{d['date']} 블로그 올리기 대기")
    required = ("json2video", "youtube_token")       # 쇼츠 제작·올리기에 꼭 필요한 것 (keys.GUIDE 이름)
    missing = [v["label"] for k, v in kp.items() if k in required and not v["set"]]
    return {"days": days, "todo": todo[:6], "keys_missing": missing}


# ---------- 시장 화면 (장중 투자자 동향·분봉·선물·밤사이 미국) ----------
# 새로고침할 때만 묻는다. 여러 사람이 연달아 눌러도 아래 시간 안에는 받아 둔 값을 쓴다 (KIS 초당 호출 제한·리소스).
MKT_TTL = {"flows": 60, "chart": 60, "fut": 20, "us": 300}
MKT_BUDGET = 6.0
_mkt_cache: dict = {}            # key -> (time, value)
_mkt_lock = threading.Lock()
US_LIVE = [("EWY", "EWY (미국 상장 한국)"), ("NQ=F", "나스닥100 선물"), ("^SOX", "필라델피아 반도체"), ("KRW=X", "원/달러")]


def _mkt_get(key: str, ttl: float, fn, errors: list, started: float):
    hit = _mkt_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    if time.monotonic() - started > MKT_BUDGET:
        return hit[1] if hit else None
    try:
        v = fn()
    except ApiError as e:
        errors.append(f"{key}: {e}")
        return hit[1] if hit else None
    except Exception as e:  # noqa: BLE001 — 한 칸이 실패해도 화면은 뜬다
        errors.append(f"{key}: {type(e).__name__}")
        return hit[1] if hit else None
    _mkt_cache[key] = (time.time(), v)
    return v


@lru_cache(maxsize=2)
def _hint_cached(data_dir: str, day: str, mtime: float, ov_mtime: float, hour: str):
    from ..analysis import marketlive
    from ..store import Store
    return marketlive.open_hint(Store(data_dir), dt.date.fromisoformat(day))


def market_live(ctx: Ctx) -> dict:
    from ..analysis import marketlive as ml
    now = now_kst()
    out: dict = {"at": now.strftime("%m/%d %H:%M:%S"), "errors": [], "kis_on": False, "demo": ctx.settings.demo,
                 "flows": {}, "chart": {}, "fut": None, "us": [], "hint": None}
    kis_on = bool(ctx.settings.get("KIS_APP_KEY") and ctx.settings.get("KIS_APP_SECRET")) and not ctx.settings.demo
    out["kis_on"] = kis_on
    started = time.monotonic()
    got_lock = _mkt_lock.acquire(timeout=MKT_BUDGET + 2)
    try:
        if ctx.settings.demo:
            out.update(_demo_market())
        elif kis_on:
            for mk in ("KOSPI", "KOSDAQ"):
                f = _mkt_get(f"flows:{mk}", MKT_TTL["flows"], lambda mk=mk: ml.parse_flows(ctx.kis.market_investor_now(mk)),
                             out["errors"], started)
                if f:
                    out["flows"][mk] = f
                c = _mkt_get(f"chart:{mk}", MKT_TTL["chart"], lambda mk=mk: ml.parse_minutes(*ctx.kis.index_minutes(mk, 60)),
                             out["errors"], started)
                if c:
                    out["chart"][mk] = dict(c, svg=ml.spark_svg(c["points"], c["prev"]))
            out["fut"] = _mkt_get("fut", MKT_TTL["fut"], lambda: ml.front_future(ctx.kis.futures_board("")),
                                  out["errors"], started)
        if not ctx.settings.demo:
            for sym, label in US_LIVE:
                q = _mkt_get(f"us:{sym}", MKT_TTL["us"], lambda sym=sym: ctx.overseas.quote(sym), out["errors"], started)
                if q:
                    out["us"].append(dict(q, symbol=sym, label=label,
                                          when=q["at"].astimezone(dt.timezone(dt.timedelta(hours=9))).strftime("%m/%d %H:%M")))
    finally:
        if got_lock:
            _mkt_lock.release()
    day = ref_day(ctx)
    if day:
        try:
            out["hint"] = _hint_cached(ctx.store.data_dir.as_posix(), day.isoformat(), _mtime(ctx), _overseas_mtime(ctx),
                                       now.strftime("%Y%m%d%H"))
        except Exception as e:  # noqa: BLE001
            out["errors"].append(f"hint: {type(e).__name__}")
        kospi = next((ix for ix in (market_overview(ctx) or {}).get("index", []) if ix.get("name") == "코스피"), None)
        out["kospi_close"] = _num(kospi.get("close")) if kospi else None
    out["watch_flows"] = watch_flows(ctx)
    return out


def watch_flows(ctx: Ctx) -> dict:
    """관심·보유 종목의 가장 최근 수집일 투자자별 순매수(억 원). 저녁 수집분이라 장중엔 전날 것."""
    watch = ctx.store.watchlist()
    day = ref_day(ctx)
    if not watch or not day:
        return {"rows": [], "day": None}
    codes = [w["code"] for w in watch]
    inv = investor_history(ctx.store, day, 5, codes=codes)
    if inv.empty:
        return {"rows": [], "day": None}
    last = inv["date"].max()
    inv = inv[inv["date"] == last]
    unit = flowmod.unit_factor(inv)
    rows = []
    names = {w["code"]: w.get("name") or name_of(ctx, w["code"]) or w["code"] for w in watch}
    for r in inv.to_dict("records"):
        def eok(k):
            v = _num(r.get(k))
            return v * unit / 1e8 if v is not None else None
        rows.append({"code": r["code"], "name": names.get(r["code"], r["code"]), "prsn": eok("prsn_ntby_tr_pbmn"),
                     "frgn": eok("frgn_ntby_tr_pbmn"), "orgn": eok("orgn_ntby_tr_pbmn")})
    order = {c: i for i, c in enumerate(codes)}
    rows.sort(key=lambda x: order.get(x["code"], 999))
    return {"rows": rows, "day": last}


def _demo_market() -> dict:
    from ..analysis import marketlive as ml
    import math as _m
    pts = [(f"{9 + i // 60:02d}{i % 60:02d}", 3375 + 18 * _m.sin(i / 40) + i * 0.05) for i in range(0, 300, 5)]
    head = {"bstp_nmix_prpr": f"{pts[-1][1]:.2f}", "prdy_nmix": "3375.33", "bstp_nmix_oprc": "3380.10",
            "bstp_nmix_hgpr": "3396.00", "bstp_nmix_lwpr": "3361.20"}
    c = ml.parse_minutes(head, [{"stck_bsop_date": "20261123", "stck_cntg_hour": t + "00", "bstp_nmix_prpr": v} for t, v in pts])
    flows = {"KOSPI": ml.parse_flows({"prsn_ntby_tr_pbmn": "-866100", "frgn_ntby_tr_pbmn": "974200",
                                      "orgn_ntby_tr_pbmn": "-992900", "etc_corp_ntby_tr_pbmn": "884800",
                                      "frgn_seln_tr_pbmn": "5000000"}),
             "KOSDAQ": ml.parse_flows({"prsn_ntby_tr_pbmn": "-35300", "frgn_ntby_tr_pbmn": "179800",
                                       "orgn_ntby_tr_pbmn": "-140300", "frgn_seln_tr_pbmn": "900000"})}
    fut = {"code": "101W12", "name": "KOSPI200 F 202612", "price": 455.80, "chg": 5.3, "chg_pct": 1.18, "high": 457.1,
           "low": 451.0, "days_left": 17, "theory": 455.2, "oi": 210000, "volume": 180000}
    return {"flows": flows, "chart": {"KOSPI": dict(c, svg=ml.spark_svg(c["points"], c["prev"]))}, "fut": fut,
            "us": [{"symbol": "EWY", "label": "EWY (미국 상장 한국)", "price": 98.2, "prev": 97.5, "change_pct": 0.72,
                    "when": "11/21 06:00"}]}


# ---------- 모의투자 (가상 매매 · 과거 시뮬레이션) ----------
def _paper_cash0(ctx: Ctx) -> float:
    from ..analysis import paper
    try:
        return float(ctx.store.meta_get("paper.cash0") or paper.CASH0)
    except ValueError:
        return float(paper.CASH0)


def _price_now(ctx: Ctx, code: str) -> tuple[float | None, str]:
    """(값, 출처) — 현재가가 되면 현재가, 아니면 마지막 종가."""
    live = live_quotes(ctx, [code])
    q = live["quotes"].get(code)
    if q and q.get("price"):
        return float(q["price"]), f"현재가 {q['at']}"
    day = ref_day(ctx)
    if day:
        p = ctx.store.read_clean("prices_krx", day)
        if p is not None and not p.empty:
            hit = p[p["code"].astype(str) == code]
            if not hit.empty and _num(hit.iloc[0].get("close")):
                return float(_num(hit.iloc[0]["close"])), f"{day:%m/%d} 종가"
    return None, ""


def paper_view(ctx: Ctx) -> dict:
    from ..analysis import paper
    trades = ctx.store.paper_trades()
    cash0 = _paper_cash0(ctx)
    pos, cash, problems = paper.replay(trades, cash0)
    held = [c for c, p in pos.items() if p.qty]
    prices = {}
    live = live_quotes(ctx, held) if held else {"quotes": {}}
    for c in held:
        q = live["quotes"].get(c)
        prices[c] = q["price"] if q else _price_now(ctx, c)[0]
    s = paper.summary(pos, cash, prices, cash0)
    s.update(trades=list(reversed(trades))[:50], n_trades=len(trades), problems=problems,
             watch=ctx.store.watchlist(), fee=paper.FEE, tax=paper.SELL_TAX)
    return s


def paper_order(ctx: Ctx, form) -> tuple[bool, str]:
    from ..analysis import paper
    from ..store import normalize_code
    if form.get("action") == "reset":
        try:
            cash0 = int(str(form.get("cash0") or paper.CASH0).replace(",", ""))
        except ValueError:
            return False, "시작 금액은 숫자로"
        if not 1_000_000 <= cash0 <= 10_000_000_000:
            return False, "시작 금액은 100만 원 ~ 100억 원"
        n = ctx.store.paper_reset()
        ctx.store.meta_set("paper.cash0", str(cash0))
        return True, f"기록 {n}건을 지우고 가상 현금 {cash0:,}원으로 다시 시작합니다."
    side = form.get("side")
    if side not in ("buy", "sell"):
        return False, "사기·팔기를 고르세요"
    try:
        code = normalize_code(form.get("code") or "")
        qty = int(str(form.get("qty") or "0").replace(",", ""))
    except ValueError:
        return False, "종목코드·수량을 확인하세요"
    memo = (form.get("memo") or "").strip()
    if side == "buy" and len(memo) < 5:
        return False, "산 이유를 한 줄(5자 이상) 남겨 주세요 — 나중에 판단을 돌아보는 데 씁니다"
    name = name_of(ctx, code) or code
    price, src = _price_now(ctx, code)
    pos, cash, _ = paper.replay(ctx.store.paper_trades(), _paper_cash0(ctx))
    held = pos[code].qty if code in pos else 0
    err = paper.check(side, qty, price or 0, cash, held)
    if err:
        return False, err
    fee, tax = paper.costs(side, qty, price)
    ctx.store.paper_add(code, name, side, qty, price, src, fee, tax, memo)
    return True, f"{name} {qty:,}주 {'샀다고' if side == 'buy' else '팔았다고'} 기록했습니다 ({src} {price:,.0f}원, 실제 주문 아님)."


SIM_TTL = 6 * 3600


def _sim_series(ctx: Ctx, symbol: str) -> list[tuple[dt.date, float]]:
    hit = _mkt_cache.get(f"sim:{symbol}")
    if hit and time.time() - hit[0] < SIM_TTL:
        return hit[1]
    if ctx.settings.demo:
        import math as _m
        import random
        rnd = random.Random(symbol)
        d, p, out = dt.date(2016, 1, 4), 100.0, []
        while d <= now_kst().date():
            if d.weekday() < 5:
                p *= 1 + rnd.gauss(0.0004, 0.018) + 0.002 * _m.sin(d.toordinal() / 300)
                out.append((d, p))
            d += dt.timedelta(days=1)
    else:
        out = [(r["date"], r["adj"]) for r in ctx.overseas.adj_history(symbol, "max")]
    _mkt_cache[f"sim:{symbol}"] = (time.time(), out)
    return out


SIM_BENCH = ("069500.KS", "KODEX 200 (코스피200, 배당 포함)")


def sim_view(ctx: Ctx, args) -> dict:
    from ..analysis import sim
    from ..store import normalize_code
    watch = ctx.store.watchlist()
    today = now_kst().date()
    out: dict = {"watch": watch, "run": None, "bench": None, "error": None}
    code = args.get("code") or (watch[0]["code"] if watch else "005930")
    try:
        code = normalize_code(code)
        y, m = (int(x) for x in (args.get("start") or f"{today.year - 5}-{today.month:02d}").split("-")[:2])
        start = dt.date(y, m, 1)
        amount = int(str(args.get("amount") or "1000").replace(",", "")) * 10_000
    except (ValueError, TypeError):
        out["error"] = "입력을 확인하세요 (시작은 2020-01 처럼, 금액은 만 원 단위 숫자)"
        return out
    monthly = args.get("mode") == "monthly"
    if not monthly and args.get("amount") is None:
        amount = 10_000_000
    if monthly and args.get("amount") is None:
        amount = 500_000
    start = min(max(start, dt.date(2000, 1, 1)), today - dt.timedelta(days=30))
    out.update(code=code, name=name_of(ctx, code) or code, start=f"{start:%Y-%m}", amount=amount, monthly=monthly,
               bench_name=SIM_BENCH[1])
    if not args.get("code"):
        return out                           # 처음 열 때는 입력 칸만 (누르기 전엔 외부 호출 없음)
    df = universe_index(ctx)
    hit = df[df["code"] == code] if not df.empty else df
    market = str(hit.iloc[0]["market"]) if len(hit) else ""
    try:
        series = _sim_series(ctx, sim.yahoo_symbol(code, market))
    except ApiError as e:
        if not market:
            try:
                series = _sim_series(ctx, f"{code}.KQ")
            except ApiError:
                out["error"] = str(e)
                return out
        else:
            out["error"] = str(e)
            return out
    run = sim.simulate(series, start, today, amount, monthly)
    if not run:
        out["error"] = "그 기간의 시세가 없습니다 (상장 전이거나 자료가 없음)"
        return out
    real_start = run.curve[0][0]
    try:
        bench = sim.simulate(_sim_series(ctx, SIM_BENCH[0]), real_start, today, amount, monthly)
    except ApiError:
        bench = None
    out.update(run=run, bench=bench, real_start=real_start, first_listed=series[0][0] if series else None,
               svg=sim.curve_svg(run, bench))
    return out


# ---------- 동종업계 비교 · 종목 찾기 (종목 마스터 재무값) ----------
@lru_cache(maxsize=2)
def _peer_frame_cached(data_dir: str, day: str):
    from ..analysis import peers
    from ..store import Store
    df = Store(data_dir).read_clean("universe", dt.date.fromisoformat(day))
    return peers.frame(df)


def peer_frame(ctx: Ctx) -> pd.DataFrame:
    days = ctx.store.clean_days("universe")
    if not days:
        return pd.DataFrame()
    return _peer_frame_cached(ctx.store.data_dir.as_posix(), days[-1].isoformat())


def peers_for(ctx: Ctx, code: str) -> dict | None:
    from ..analysis import peers
    try:
        return peers.compare(peer_frame(ctx), code)
    except Exception:  # noqa: BLE001 — 비교가 실패해도 종목 화면은 뜬다
        return None


def find_view(ctx: Ctx, args) -> dict:
    from ..analysis import peers
    df = peer_frame(ctx)
    preset = args.get("preset")
    a = dict(args.items()) if hasattr(args, "items") else dict(args)
    if preset in peers.PRESETS:
        a.update(peers.PRESETS[preset][1])
    res = peers.screen(df, a)
    watch = set(ctx.store.watch_codes())
    for r in res["rows"]:
        r["watched"] = r["code"] in watch
    days = ctx.store.clean_days("universe")
    fin_ym = df["fin_ym"].mode().iloc[0] if not df.empty else ""
    return {"res": res, "args": a, "sectors": peers.sector_options(df), "sorts": peers.SORTS, "presets": peers.PRESETS,
            "preset": preset, "has_fin": not df.empty, "as_of": days[-1] if days else None, "fin_ym": fin_ym}
