"""시장 화면: 장중 투자자 동향·지수 분봉·코스피200 선물 응답을 화면용으로 바꾸고, 밤사이 미국 → 코스피 시가 참고값.

한국투자증권 응답은 문서마다 단위·부호 표기가 달라 여기서 한 번에 맞춘다.
시가 참고값은 고정 가중치(EWY 50% 등)가 아니라 이 보드에 쌓인 과거 자료로 계수를 잡고,
'그냥 어제 종가 그대로(0%)'보다 실제로 잘 맞혔는지 성적표를 같이 낸다. 못 맞혔으면 그렇게 표시한다.
"""
from __future__ import annotations

import datetime as dt
import math

import numpy as np
import pandas as pd

from .forecast import next_trading_day, overnight, session_return
from .history import _to_num, overseas_latest, price_history

WHO = [("prsn", "개인"), ("frgn", "외국인"), ("orgn", "기관계"), ("etc_corp", "기타법인")]
HINT_DAYS = 120          # 계수를 잡는 기간 (거래일)
HINT_TEST = 40           # 성적표 기간 — 그날 전까지의 자료만으로 계수를 잡아 맞혀 본다
GAP_CLIP = 0.3


def _f(v) -> float | None:
    try:
        x = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def signed(v, sign) -> float | None:
    """KIS 대비값: 부호 칸(1·2 상승, 3 보합, 4·5 하락)이 있으면 그것을 따른다."""
    x = _f(v)
    if x is None:
        return None
    s = str(sign or "").strip()
    if s in ("4", "5"):
        return -abs(x)
    if s in ("1", "2"):
        return abs(x)
    return x


def money_unit(out: dict) -> float:
    """금액 칸을 원으로 바꾸는 배수. 주체별 매도 금액 합(그날 거래대금 수준)의 크기로 정한다."""
    gross = sum(abs(_f(out.get(f"{p}_seln_tr_pbmn")) or 0) for p, _ in WHO[:3])
    if gross >= 1e10:
        return 1.0
    if gross >= 1e7:
        return 1e3
    return 1e6           # 한국투자증권 기본: 백만 원


def parse_flows(out: dict) -> dict | None:
    """{'rows': [{key, label, eok}], 'unit'} — 순매수 금액(억 원). 기타법인은 응답에 있으면 그대로, 없으면 나머지로 계산."""
    if not out:
        return None
    unit = money_unit(out)
    rows, total = [], 0.0
    for key, label in WHO:
        v = _f(out.get(f"{key}_ntby_tr_pbmn"))
        calc = False
        if v is None and key == "etc_corp":
            v, calc = -total * 1e8 / unit if rows else None, True
        if v is None:
            continue
        eok = v * unit / 1e8
        if not calc:
            total += eok
        rows.append({"key": key, "label": label + (" (계산)" if calc else ""), "eok": eok})
    if not rows:
        return None
    mx = max(abs(r["eok"]) for r in rows) or 1
    for r in rows:
        r["w"] = abs(r["eok"]) / mx * 50          # 막대: 가운데 기준 좌우 최대 50%
    return {"rows": rows, "unit": {1.0: "원", 1e3: "천 원", 1e6: "백만 원"}[unit]}


def parse_minutes(head: dict, rows: list[dict]) -> dict | None:
    pts = []
    for r in rows:
        v = _f(r.get("bstp_nmix_prpr"))
        t = str(r.get("stck_cntg_hour") or "")
        if v and len(t) >= 4:
            pts.append((str(r.get("stck_bsop_date") or ""), t[:4], v))
    pts = sorted(set(pts))
    if pts:                                   # 오늘 것만 (응답에 어제 봉이 섞여 와도)
        last_day = pts[-1][0]
        pts = [p for p in pts if p[0] == last_day]
    last = _f(head.get("bstp_nmix_prpr")) or (pts[-1][2] if pts else None)
    prev = _f(head.get("prdy_nmix"))
    chg = signed(head.get("bstp_nmix_prdy_vrss"), head.get("prdy_vrss_sign"))
    if prev is None and last is not None and chg is not None:
        prev = last - chg
    if last is None:
        return None
    if chg is None and prev:
        chg = last - prev
    return {"last": last, "prev": prev, "chg": chg, "chg_pct": (chg / prev * 100) if chg is not None and prev else None,
            "open": _f(head.get("bstp_nmix_oprc")), "high": _f(head.get("bstp_nmix_hgpr")), "low": _f(head.get("bstp_nmix_lwpr")),
            "points": [(t, v) for _, t, v in pts]}


def spark_svg(points: list[tuple[str, float]], prev: float | None, w: int = 320, h: int = 110) -> str:
    """분봉 선 + 전일 종가 점선. 오른쪽 빈 곳은 아직 안 온 시간 (09:00~15:30 기준)."""
    if len(points) < 2:
        return ""

    def mins(t: str) -> int:
        return int(t[:2]) * 60 + int(t[2:4])
    t0, t1 = 9 * 60, 15 * 60 + 30
    vals = [v for _, v in points] + ([prev] if prev else [])
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.08 or 1
    lo, hi = lo - pad, hi + pad

    def xy(t: str, v: float) -> str:
        x = (min(max(mins(t), t0), t1) - t0) / (t1 - t0) * w
        y = h - (v - lo) / (hi - lo) * h
        return f"{x:.1f},{y:.1f}"
    up = prev is None or points[-1][1] >= prev
    line = " ".join(xy(t, v) for t, v in points)
    base = ""
    if prev:
        y = h - (prev - lo) / (hi - lo) * h
        base = f'<line x1="0" y1="{y:.1f}" x2="{w}" y2="{y:.1f}" class="mk-base"/>'
    return (f'<svg viewBox="0 0 {w} {h}" class="mk-spark {"up" if up else "down"}" preserveAspectRatio="none" '
            f'role="img" aria-label="오늘 지수 흐름">{base}<polyline points="{line}" class="mk-line"/></svg>')


def front_future(rows: list[dict]) -> dict | None:
    """전광판에서 최근월물(잔존일수가 가장 짧은 것) 하나."""
    best = None
    for r in rows:
        days = _f(r.get("hts_rmnn_dynu"))
        price = _f(r.get("futs_prpr"))
        if price is None:
            continue
        key = days if days is not None and days >= 0 else 9999
        if best is None or key < best[0]:
            best = (key, r)
    if not best:
        return None
    r = best[1]
    return {"code": (r.get("futs_shrn_iscd") or "").strip(), "name": (r.get("hts_kor_isnm") or "").strip(),
            "price": _f(r.get("futs_prpr")), "chg": signed(r.get("futs_prdy_vrss"), r.get("prdy_vrss_sign")),
            "chg_pct": signed(r.get("futs_prdy_ctrt"), r.get("prdy_vrss_sign")), "high": _f(r.get("futs_hgpr")),
            "low": _f(r.get("futs_lwpr")), "days_left": _f(r.get("hts_rmnn_dynu")), "theory": _f(r.get("hts_thpr")),
            "oi": _f(r.get("hts_otst_stpl_qty")), "volume": _f(r.get("acml_vol"))}


# ---------- 밤사이 미국 → 코스피 시가 참고값 ----------

def market_gaps(store, day: dt.date, n: int = HINT_DAYS) -> pd.DataFrame:
    """날짜별 시장 시가 갭 = 전 종목 (시가 ÷ 전날 종가 − 1)을 전날 시가총액으로 가중 평균. 코스피 시가 갭의 대용."""
    p = price_history(store, day, n + 1, columns=["date", "code", "open", "close", "mktcap"])
    if p.empty:
        return pd.DataFrame(columns=["prev_date", "date", "gap"])
    p = _to_num(p, ["open", "close", "mktcap"]).sort_values(["code", "date"])
    g = p.groupby("code", sort=False)
    p = p.assign(prev_close=g["close"].shift(1), prev_date=g["date"].shift(1), w=g["mktcap"].shift(1))
    p["gap"] = p["open"] / p["prev_close"] - 1
    p = p[np.isfinite(p["gap"]) & (p["gap"].abs() < GAP_CLIP) & (p["w"] > 0) & (p["open"] > 0)]
    if p.empty:
        return pd.DataFrame(columns=["prev_date", "date", "gap"])
    out = p.groupby("date").apply(lambda d: pd.Series({"gap": float(np.average(d["gap"], weights=d["w"])),
                                                       "prev_date": d["prev_date"].max()}), include_groups=False)
    return out.reset_index().sort_values("date")[["prev_date", "date", "gap"]]


def _ewy_by_pair(ov: pd.DataFrame, pairs: pd.DataFrame) -> list[float | None]:
    e = ov[ov["symbol"] == "EWY"].sort_values("date")
    if e.empty:
        return [None] * len(pairs)
    e = e.assign(ret=e["close"].pct_change())
    dates = list(e["date"])
    out = []
    for prev_d, t in zip(pairs["prev_date"], pairs["date"]):
        idx = [i for i, d in enumerate(dates) if prev_d <= d < t]
        out.append(session_return(e.iloc[idx]) if idx else (0.0 if dates and dates[-1] >= prev_d else None))
    return out


def fit_beta(x: np.ndarray, y: np.ndarray) -> float:
    den = float((x * x).sum())
    return float((x * y).sum() / den) if den > 0 else 0.0


def open_hint(store, day: dt.date | None = None, now_utc: dt.datetime | None = None) -> dict | None:
    """{'beta','n','sigma','mae','mae_zero','better','est','lo','hi','ewy','target','base'}."""
    day = day or store.latest_clean_day("prices_krx")
    if not day:
        return None
    ov = overseas_latest(store)
    if ov.empty:
        return None
    gaps = market_gaps(store, day)
    if len(gaps) < 30:
        return None
    gaps = gaps.assign(ewy=_ewy_by_pair(ov, gaps)).dropna()
    x, y = gaps["ewy"].to_numpy(float), gaps["gap"].to_numpy(float)
    errs, zero = [], []
    for i in range(max(20, len(gaps) - HINT_TEST), len(gaps)):      # 그날 전 자료로만 계수 → 그날 맞혀 보기
        b = fit_beta(x[:i], y[:i])
        errs.append(abs(b * x[i] - y[i]))
        zero.append(abs(y[i]))
    beta = fit_beta(x, y)
    resid = y - beta * x
    out = {"beta": beta, "n": int(len(gaps)), "sigma": float(np.std(resid)), "tested": len(errs),
           "mae": float(np.mean(errs)) if errs else None, "mae_zero": float(np.mean(zero)) if zero else None}
    out["better"] = bool(errs) and out["mae"] < out["mae_zero"] * 0.95
    target = next_trading_day(day)
    ewy = overnight(ov, "EWY", day, target, now_utc)
    out.update(target=target, ewy=ewy, est=None, lo=None, hi=None)
    if ewy is not None:
        est = beta * ewy
        out.update(est=est, lo=est - out["sigma"], hi=est + out["sigma"])
    return out
