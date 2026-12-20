"""매물대(가격대별 거래량) 추정 — 최근 N거래일 거래량을 그날 저가~고가에 고르게 나눠 쌓고, 가장 많이 몰린 구간을 찾는다.

틱 자료가 없어 '추정'이다. 매물대가 지지·저항이 된다는 말은 경향일 뿐 법칙이 아니다 — 화면에 그렇게 적는다.
"""
from __future__ import annotations

import math

BINS = 20
WINDOW = 3          # 붙어 있는 3칸(가격 범위의 15%)을 한 띠로


def _ok(v) -> bool:
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v) and v > 0


def profile(highs: list, lows: list, closes: list, volumes: list, n: int = 60) -> dict | None:
    rows = [(h, l, c, v) for h, l, c, v in zip(highs[-n:], lows[-n:], closes[-n:], volumes[-n:]) if _ok(c) and _ok(v)]
    if len(rows) < 20:
        return None
    rows = [((h if _ok(h) else c), (l if _ok(l) else c), c, v) for h, l, c, v in rows]
    lo = min(r[1] for r in rows)
    hi = max(r[0] for r in rows)
    if hi <= lo:
        return None
    step = (hi - lo) / BINS
    bins = [0.0] * BINS
    for h, l, _, v in rows:
        a = min(BINS - 1, int((l - lo) / step))
        b = min(BINS - 1, int((h - lo) / step))
        share = v / (b - a + 1)
        for k in range(a, b + 1):
            bins[k] += share
    total = sum(bins) or 1.0
    best, best_i = -1.0, 0
    for i in range(BINS - WINDOW + 1):
        s = sum(bins[i:i + WINDOW])
        if s > best:
            best, best_i = s, i
    band_lo, band_hi = lo + step * best_i, lo + step * (best_i + WINDOW)
    last = rows[-1][2]
    where = "above" if last > band_hi else "below" if last < band_lo else "inside"
    return {"lo": band_lo, "hi": band_hi, "share": best / total * 100, "where": where, "days": len(rows),
            "bins": [b / total * 100 for b in bins], "range": (lo, hi)}
