import datetime as dt

from bkkstock.analysis import longterm as lt


def test_passed_funds_meet_rules():
    r = lt.RULES
    for f in lt.FUNDS:
        if f["pass"] != "통과":
            assert f["note"], f["code"]                                   # 관찰·조건부는 이유가 있어야 함
            continue
        cap = r["fee_bond"] if f["cat"] in ("KBOND", "UST_L", "UST_S", "GOLD") else \
            r["fee_mix"] if f["cat"] in ("TDF", "MIX") else r["fee_equity"]
        assert f["fee"] <= cap, f["code"]
        assert f["nav"] >= r["nav_min"], f["code"]
        assert f["listed"] < r["listed_before"], f["code"]
    assert len({f["code"] for f in lt.FUNDS}) == len(lt.FUNDS)
    assert {f["cat"] for f in lt.FUNDS} == {k for k, _, _ in lt.CATS}


def test_allocations_sum_and_irp_limit():
    for p in lt.allocations():
        for a in p["accounts"]:
            assert a["total"] == 100, (p["name"], a["name"])
            assert all(it["pass"] == "통과" for it in a["rows"]), (p["name"], a["name"])   # 예시에는 통과한 것만
            if a["name"] == "IRP":
                assert a["risky"] <= lt.IRP_RISKY_MAX
    neutral = {a["name"]: a for a in lt.allocations()[1]["accounts"]}
    assert neutral["IRP"]["risky"] == 55 and neutral["IRP"]["eq"] == 60


def test_view_stale_and_age():
    v = lt.view(dt.date(2026, 12, 1), age=40)
    assert not v["stale"] and v["age_left"] == 20
    assert v["cats"][0]["rows"][0]["pass"] == "통과"
    assert lt.view(dt.date(2027, 9, 1))["stale"]
    assert lt.view(age=70)["age_left"] is None
    assert lt.BY_CODE["360750"]["fee_txt"] == "0.0068%" and lt.BY_CODE["069500"]["fee_txt"] == "0.15%"
