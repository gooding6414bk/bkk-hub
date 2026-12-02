import datetime as dt
import random

import pandas as pd
import pytest

from bkkstock.analysis import marketlive as ml
from bkkstock.analysis import paper, sim
from bkkstock.timeutil import trading_days_back


def test_flows_unit_and_computed_other():
    f = ml.parse_flows({"prsn_ntby_tr_pbmn": "-866100", "frgn_ntby_tr_pbmn": "974200", "orgn_ntby_tr_pbmn": "-992900",
                        "frgn_seln_tr_pbmn": "5000000"})                       # 백만 원 단위
    eok = {r["key"]: round(r["eok"]) for r in f["rows"]}
    assert eok == {"prsn": -8661, "frgn": 9742, "orgn": -9929, "etc_corp": 8848}        # 기타법인 = −(나머지 합)
    assert f["rows"][-1]["label"] == "기타법인 (계산)" and f["unit"] == "백만 원"
    g = ml.parse_flows({"prsn_ntby_tr_pbmn": str(-866100 * 10**6), "frgn_seln_tr_pbmn": str(5 * 10**12),
                        "etc_corp_ntby_tr_pbmn": str(10**10)})                   # 원 단위로 오면
    assert round(g["rows"][0]["eok"]) == -8661 and g["rows"][-1]["label"] == "기타법인" and g["unit"] == "원"
    assert max(r["w"] for r in f["rows"]) == 50
    assert ml.parse_flows({}) is None


def test_signed_and_minutes():
    assert ml.signed("5.3", "5") == -5.3 and ml.signed("-5.3", "2") == 5.3 and ml.signed("1,234", "") == 1234
    rows = [{"stck_bsop_date": "20261201", "stck_cntg_hour": "153000", "bstp_nmix_prpr": "1"},
            {"stck_bsop_date": "20261202", "stck_cntg_hour": "090200", "bstp_nmix_prpr": "3360"},
            {"stck_bsop_date": "20261202", "stck_cntg_hour": "090100", "bstp_nmix_prpr": "3350"}]
    c = ml.parse_minutes({"bstp_nmix_prpr": "3360", "bstp_nmix_prdy_vrss": "15", "prdy_vrss_sign": "5"}, rows)
    assert c["points"] == [("0901", 3350.0), ("0902", 3360.0)]             # 어제 봉은 빠지고 시간 순
    assert c["chg"] == -15 and c["prev"] == 3375 and round(c["chg_pct"], 3) == round(-15 / 3375 * 100, 3)
    assert "polyline" in ml.spark_svg(c["points"], c["prev"]) and ml.spark_svg([], None) == ""


def test_front_future():
    f = ml.front_future([{"futs_shrn_iscd": "101X03", "futs_prpr": "460", "hts_rmnn_dynu": "100"},
                         {"futs_shrn_iscd": "101W12", "futs_prpr": "455.8", "futs_prdy_vrss": "5.3", "prdy_vrss_sign": "2",
                          "hts_rmnn_dynu": "9"}])
    assert f["code"] == "101W12" and f["chg"] == 5.3 and f["days_left"] == 9
    assert ml.front_future([]) is None


def test_open_hint_learns_beta_and_scores(store):
    rnd = random.Random(1)
    days = trading_days_back(dt.date(2026, 11, 20), 90)
    ewy = {d: rnd.gauss(0, 0.015) for d in days}
    rows, px = [], {c: 10000.0 for c in ("000001", "000002")}
    ov = []
    for i, d in enumerate(days):
        if i:
            prev = days[i - 1]
            ov.append({"symbol": "EWY", "date": prev, "open": 100.0, "close": 100.0 * (1 + ewy[d])})   # 한국 전날 밤 미국 세션
        for c in px:
            gap = 0.6 * ewy[d] + rnd.gauss(0, 0.002) if i else 0.0
            o = px[c] * (1 + gap)
            px[c] = o * (1 + rnd.gauss(0, 0.01))
            rows.append({"date": d.strftime("%Y%m%d"), "code": c, "open": round(o, 2), "close": round(px[c], 2),
                         "mktcap": 1e11})
    for d in days:
        store.write_clean("prices_krx", d, pd.DataFrame([r for r in rows if r["date"] == d.strftime("%Y%m%d")]))
    ov.append({"symbol": "EWY", "date": days[-1], "open": 100.0, "close": 102.0})       # 마지막 밤 +2%
    store.write_clean("overseas", days[-1], pd.DataFrame(ov))
    h = ml.open_hint(store, days[-1], now_utc=dt.datetime(2026, 11, 23, 0, 0, tzinfo=dt.timezone.utc))
    assert h["beta"] == pytest.approx(0.6, abs=0.05) and h["better"] and h["tested"] == 40
    assert h["est"] == pytest.approx(0.02 * h["beta"]) and h["lo"] < h["est"] < h["hi"]
    early = ml.open_hint(store, days[-1], now_utc=dt.datetime(2026, 11, 20, 18, 0, tzinfo=dt.timezone.utc))
    assert early["est"] is None                                               # 미국장이 아직 안 끝남


def _series(prices, start=dt.date(2020, 1, 1)):
    out, d = [], start
    for p in prices:
        while d.weekday() >= 5:
            d += dt.timedelta(days=1)
        out.append((d, p))
        d += dt.timedelta(days=1)
    return out


def test_simulate_lump_and_monthly():
    s = _series([100, 120, 60, 90, 150])
    r = sim.simulate(s, s[0][0], s[-1][0], 1_000_000)
    assert r.invested == 1_000_000 and r.value == pytest.approx(1_500_000) and r.mdd == pytest.approx(-0.5)
    assert (r.mdd_peak, r.mdd_trough) == (s[1][0], s[2][0]) and r.under_days == 2 and r.cagr is None   # 60·90 두 날 고점 아래, 1년 미만
    long = _series([100 + i * 0.1 for i in range(600)])
    m = sim.simulate(long, long[0][0], long[-1][0], 100_000, monthly=True)
    months = {(d.year, d.month) for d, _ in long}
    assert m.invested == 100_000 * len(months) and m.worst_year is not None and m.mdd == 0
    assert "polyline" in sim.curve_svg(m, r)
    assert sim.simulate(s, dt.date(2030, 1, 1), dt.date(2030, 2, 1), 1) is None
    assert sim.yahoo_symbol("035720", "kosdaq") == "035720.KQ" and sim.yahoo_symbol("005930", "kospi") == "005930.KS"


def test_paper_replay_costs_and_checks():
    trades = [{"code": "005930", "name": "삼성전자", "side": "buy", "qty": 10, "price": 100000, "fee": 150, "tax": 0, "memo": "이유"},
              {"code": "005930", "name": "삼성전자", "side": "sell", "qty": 4, "price": 110000, "fee": 66, "tax": 880}]
    pos, cash, problems = paper.replay(trades, 10_000_000)
    p = pos["005930"]
    assert p.qty == 6 and p.avg == pytest.approx(100015) and not problems
    assert p.realized == pytest.approx(4 * (110000 - 100015) - 66 - 880)
    assert cash == pytest.approx(10_000_000 - 1_000_150 + 440_000 - 946)
    s = paper.summary(pos, cash, {"005930": 120000}, 10_000_000)
    assert s["rows"][0]["pnl"] == pytest.approx(6 * 120000 - 6 * 100015) and s["total"] == pytest.approx(cash + 720000)
    assert paper.costs("sell", 4, 110000) == (66, 880)
    assert "모자랍니다" in paper.check("buy", 1000, 100000, 50_000, 0)
    assert "많이 팔" in paper.check("sell", 7, 1, 0, 6) and paper.check("buy", 0, 1, 1, 0)
    assert paper.check("buy", 1, 100, 1000, 0) is None
