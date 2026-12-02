"""과거 시뮬레이션 — '그때 샀다면'. 한 번에 사기(목돈)와 매달 사기(적립)를 같은 기간 기준 지수와 나란히 본다.

수익률보다 '그 사이 얼마나 빠졌고 얼마나 오래 원금 아래였나'를 같이 보여 주는 것이 목적이다.
가격은 배당을 다시 넣은 수정 종가(세금·수수료 전). 지금 아는 종목을 과거로 돌려 보는 것이라
살아남은 종목만 고르게 되는 편향(생존 편향)이 있다 — 화면에 그대로 적는다.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass


@dataclass
class Run:
    invested: float
    value: float
    ret: float                 # 넣은 돈 대비
    cagr: float | None         # 목돈일 때만 (연 복리)
    mdd: float                 # 평가액 기준 최대 낙폭 (음수)
    mdd_peak: dt.date | None
    mdd_trough: dt.date | None
    under_days: int            # 평가액이 넣은 돈보다 적었던 날 수 (적립) / 고점 회복까지 가장 길었던 날 수 (목돈)
    worst_year: float | None   # 1년(약 250거래일) 보유 중 가장 나빴던 수익률
    curve: list                # [(date, 평가액, 넣은 돈)] 120개 안팎으로 줄임


def _months(start: dt.date, end: dt.date) -> list[tuple[int, int]]:
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def simulate(series: list[tuple[dt.date, float]], start: dt.date, end: dt.date, amount: float,
             monthly: bool = False) -> Run | None:
    """series: [(날짜, 수정 종가)] 오래된 순. monthly 면 매달 첫 거래일에 amount 씩, 아니면 첫날 amount 한 번."""
    pts = [(d, p) for d, p in series if start <= d <= end and p and p > 0]
    if len(pts) < 2:
        return None
    buy_days = set()
    if monthly:
        seen = set()
        for d, _ in pts:
            if (d.year, d.month) not in seen:
                seen.add((d.year, d.month))
                buy_days.add(d)
    else:
        buy_days.add(pts[0][0])
    shares = invested = 0.0
    curve, peak, peak_d = [], 0.0, pts[0][0]
    mdd, mdd_pk, mdd_tr = 0.0, None, None
    under, run_under, longest = 0, 0, 0
    for d, p in pts:
        if d in buy_days:
            shares += amount / p
            invested += amount
        v = shares * p
        curve.append((d, v, invested))
        # 낙폭은 '가격' 기준 (적립식은 새 돈이 들어와 평가액 고점이 계속 바뀌므로 가격 고점으로 본다)
        if p > peak:
            peak, peak_d, run_under = p, d, 0
        else:
            run_under += 1
            longest = max(longest, run_under)
        dd = p / peak - 1
        if dd < mdd:
            mdd, mdd_pk, mdd_tr = dd, peak_d, d
        if v < invested:
            under += 1
    value = shares * pts[-1][1]
    years = (pts[-1][0] - pts[0][0]).days / 365.25
    cagr = (value / invested) ** (1 / years) - 1 if not monthly and years >= 1 and invested else None
    worst = None
    prices = [p for _, p in pts]
    if len(prices) > 250:
        worst = min(prices[i + 250] / prices[i] - 1 for i in range(len(prices) - 250))
    step = max(1, len(curve) // 120)
    small = curve[::step]
    if small[-1] is not curve[-1]:
        small.append(curve[-1])
    return Run(invested=invested, value=value, ret=value / invested - 1 if invested else 0.0, cagr=cagr, mdd=mdd,
               mdd_peak=mdd_pk, mdd_trough=mdd_tr, under_days=under if monthly else longest, worst_year=worst,
               curve=small)


def curve_svg(run: Run, bench: Run | None = None, w: int = 320, h: int = 120) -> str:
    """평가액(선) · 넣은 돈(점선) · 기준 지수 평가액(옅은 선)."""
    pts = run.curve
    if len(pts) < 2:
        return ""
    t0, t1 = pts[0][0].toordinal(), pts[-1][0].toordinal()
    vals = [v for _, v, _ in pts] + [i for _, _, i in pts] + ([v for _, v, _ in bench.curve] if bench else [])
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.06 or 1
    lo, hi = max(0.0, lo - pad), hi + pad

    def line(rows, k):
        return " ".join(f"{(d.toordinal() - t0) / max(1, t1 - t0) * w:.1f},{h - (r[k] - lo) / (hi - lo) * h:.1f}"
                        for d, *r in [(x[0], x[1], x[2]) for x in rows])
    parts = []
    if bench:
        parts.append(f'<polyline points="{line(bench.curve, 0)}" class="sim-bench"/>')
    parts.append(f'<polyline points="{line(pts, 1)}" class="sim-inv"/>')
    parts.append(f'<polyline points="{line(pts, 0)}" class="sim-val {"up" if run.ret >= 0 else "down"}"/>')
    return (f'<svg viewBox="0 0 {w} {h}" class="sim-svg" preserveAspectRatio="none" role="img" '
            f'aria-label="평가액 흐름">{"".join(parts)}</svg>')


def yahoo_symbol(code: str, market: str | None) -> str:
    m = (market or "").lower()
    return f"{code}.KQ" if "kosdaq" in m or m == "kq" else f"{code}.KS"
