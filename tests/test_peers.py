import pandas as pd
import pytest

from bkkstock.analysis import peers, volprofile


def _uni():
    rows = []
    for i in range(8):                                   # 코스피 화학 8곳: 시총 1000, 영업이익 100·200…
        rows.append({"code": f"0000{i:02d}", "name": f"화학{i}", "market": "KOSPI", "group": "ST", "sector_l": "0027",
                     "sector_m": "0008", "sales": str(1000 * (i + 1)), "op_income": str(100 * (i + 1)),
                     "roe": str(5 + i), "fin_ym": "20260930", "mktcap_eok": "1000", "preferred": "0", "spac": "N",
                     "halted": "N", "administrative": "N", "liquidation": "N", "market_warning": "00"})
    rows.append(dict(rows[0], code="000099", name="적자", op_income="-50"))
    rows.append(dict(rows[0], code="000098", name="옛기준", fin_ym="20241231", op_income="1"))       # 기준월 달라 배수 비교 제외
    rows.append(dict(rows[0], code="000097", name="정지", halted="Y"))
    rows.append(dict(rows[0], code="000096", name="금융사", sector_m="0000", sector_l="0021", roe="9"))
    rows.append(dict(rows[0], code="000095", name="ETF", group="EF"))
    return pd.DataFrame(rows)


def test_frame_and_compare():
    df = peers.frame(_uni())
    assert "000095" not in set(df["code"]) and df.loc[df["code"] == "000097", "risky"].item()
    assert df.loc[df["code"] == "000099", "por"].isna().item()                     # 영업적자 → 배수 없음
    r = peers.compare(df, "000007")                                                  # 시총 1000 / 영업이익 800 = 1.25배
    assert r["sector_name"] == "화학"
    por = next(x for x in r["rows"] if x["key"] == "por")
    # 같은 기준월·흑자인 다른 화학사: 000000~000006(10, 5, 3.33, 2.5, 2, 1.67, 1.43) + 정지 회사(10) → 중앙값 (2.5+3.33)/2
    med = (2.5 + 1000 / 300) / 2
    assert por["n"] == 8 and por["median"] == pytest.approx(med) and por["diff"] == pytest.approx((1.25 / med - 1) * 100)
    opm = next(x for x in r["rows"] if x["key"] == "opm")
    assert opm["mine"] == pytest.approx(10) and opm["diff"] is None
    fin = peers.compare(df, "000096")
    assert fin["financial"] and [x["key"] for x in fin["rows"]] == ["roe"]
    assert peers.compare(df, "999999") is None and peers.compare(pd.DataFrame(), "1") is None


def test_screen_filters_and_presets():
    df = peers.frame(_uni())
    s = peers.screen(df, {"sort": "por"})
    assert s["rows"][0]["name"] == "화학7" and "000097" not in [r["code"] for r in s["rows"]]     # 배수 낮은 순, 정지 종목은 기본 제외
    assert peers.screen(df, {"risky": "1"})["total"] == s["total"] + 1
    assert [r["code"] for r in peers.screen(df, {"roe_min": "11", "op_pos": "1", "sort": "roe"})["rows"]] == ["000007", "000006"]
    cheap = peers.screen(df, {"cheap": "1"})
    assert cheap["total"] and all(r["por"] <= r["peer_por"] * 0.7 for r in cheap["rows"])
    assert peers.screen(df, {"q": "화학7"})["rows"][0]["code"] == "000007"
    assert peers.screen(df, {"market": "KOSDAQ"})["total"] == 0
    assert any(label.startswith("화학 (코스피") for _, label, _ in peers.sector_options(df))


def test_volume_profile():
    highs = [110] * 30 + [210] * 30
    lows = [100] * 30 + [200] * 30
    closes = [105] * 30 + [205] * 30
    vols = [10] * 30 + [1] * 30                                                       # 거래는 100~110원에 몰림
    vp = volprofile.profile(highs, lows, closes, vols)
    assert vp["lo"] <= 100 and vp["hi"] >= 105 and vp["hi"] <= 120 and vp["where"] == "above" and vp["share"] > 80
    assert volprofile.profile(highs[:5], lows[:5], closes[:5], vols[:5]) is None


def test_candle_chart_band_and_tap_data():
    import json
    from html import unescape
    import re
    from bkkstock.web import charts
    svg = charts.candle_chart(["2026-12-01", "2026-12-02"], [100, 102], [105, 106], [99, 101], [102, 104], [1e9, 2e9],
                              band=(100, 103))
    assert 'class="c-band"' in svg and 'class="c-guide"' in svg and "chart candle" in svg
    data = json.loads(unescape(re.search(r'data-ohlc="([^"]+)"', svg).group(1)))
    assert data[1] == ["2026-12-02", 102.0, 106.0, 101.0, 104.0, 2e9]
    assert 'class="c-band"' not in charts.candle_chart(["a", "b"], [1, 2], [2, 3], [1, 1], [2, 3], [1, 1])
