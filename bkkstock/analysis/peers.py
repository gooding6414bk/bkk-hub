"""동종업계 비교와 종목 찾기 — 한국투자증권 종목 마스터의 업종 코드·재무값(매출·영업이익·ROE·시가총액).

마스터의 당기순이익 칸은 5자리라 큰 회사는 잘려 있어 PER 을 여기서 계산하지 않는다.
대신 '시가총액 ÷ 영업이익'(POR)과 '시가총액 ÷ 매출'(PSR), 영업이익률, ROE 를 같은 업종의 중앙값과 비교한다.
배수는 기준년월이 같은 회사끼리만 비교한다(기간이 다르면 비교가 틀어짐). 자기 자신은 중앙값에서 뺀다.
가격 움직임으로 고르는 정렬(급등·거래량·패턴 점수)은 일부러 없다 — 보드 원칙.
"""
from __future__ import annotations

import math

import pandas as pd

# idxcode.mst (한국투자증권 업종 마스터) 의 코스피(0)·코스닥(1) 업종 이름. 코드는 거의 바뀌지 않는다 (2026-12 확인).
SECTOR_NAMES = {
    "0005": "음식료·담배", "0006": "섬유·의류", "0007": "종이·목재", "0008": "화학", "0009": "제약", "0010": "비금속",
    "0011": "금속", "0012": "기계·장비", "0013": "전기·전자", "0014": "의료·정밀기기", "0015": "운송장비·부품", "0016": "유통",
    "0017": "전기·가스", "0018": "건설", "0019": "운송·창고", "0020": "통신", "0021": "금융", "0024": "증권", "0025": "보험",
    "0026": "일반서비스", "0027": "제조", "0028": "부동산", "0029": "IT 서비스", "0030": "오락·문화",
    "1006": "일반서비스", "1009": "제조", "1010": "건설", "1011": "유통", "1013": "운송·창고", "1014": "금융",
    "1015": "오락·문화", "1019": "음식료·담배", "1020": "섬유·의류", "1021": "종이·목재", "1022": "출판·매체복제",
    "1023": "화학", "1024": "제약", "1025": "비금속", "1026": "금속", "1027": "기계·장비", "1028": "전기·전자",
    "1029": "의료·정밀기기", "1030": "운송장비·부품", "1031": "기타제조", "1032": "통신", "1033": "IT 서비스",
}
FINANCIAL = {"0021", "0024", "0025", "1014"}     # 금융업은 매출·영업이익 개념이 달라 배수 비교를 빼고 ROE 만
MIN_PEERS = 5


def _f(v) -> float | None:
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _sector(l_code, m_code) -> tuple[str, str]:
    m, l_ = str(m_code or "").strip().zfill(4), str(l_code or "").strip().zfill(4)
    if m != "0000" and m in SECTOR_NAMES:
        return m, SECTOR_NAMES[m]
    if l_ != "0000" and l_ in SECTOR_NAMES:
        return l_, SECTOR_NAMES[l_]
    return "", ""


def frame(uni: pd.DataFrame) -> pd.DataFrame:
    """종목 마스터(그날 universe) → 비교용 표. 주권(ST)만, 우선주·스팩 제외."""
    if uni is None or uni.empty or "sales" not in uni.columns:
        return pd.DataFrame()
    df = uni[uni["group"] == "ST"].copy()
    if "preferred" in df.columns:
        df = df[df["preferred"].fillna("0").astype(str).isin(["0", "", "None"])]
    if "spac" in df.columns:
        df = df[df["spac"].fillna("N").astype(str) != "Y"]
    sec = [_sector(a, b) for a, b in zip(df["sector_l"], df["sector_m"])]
    df["sector"] = [s[0] for s in sec]
    df["sector_name"] = [s[1] for s in sec]
    for c in ("mktcap_eok", "sales", "op_income", "roe"):
        df[c] = [_f(v) for v in df[c]]
    df["fin_ym"] = df["fin_ym"].astype(str).str.strip()
    pos = (df["op_income"] > 0) & (df["mktcap_eok"] > 0)
    df["por"] = (df["mktcap_eok"] / df["op_income"]).where(pos)
    df["psr"] = (df["mktcap_eok"] / df["sales"]).where((df["sales"] > 0) & (df["mktcap_eok"] > 0))
    df["opm"] = (df["op_income"] / df["sales"] * 100).where(df["sales"] > 0)
    flags = pd.Series(False, index=df.index)
    for col, bad in (("halted", "Y"), ("administrative", "Y"), ("liquidation", "Y")):
        if col in df.columns:
            flags |= df[col].astype(str).eq(bad)
    if "market_warning" in df.columns:
        flags |= df["market_warning"].astype(str).isin(["02", "03"])
    df["risky"] = flags
    keep = ["code", "name", "market", "sector", "sector_name", "mktcap_eok", "sales", "op_income", "roe", "fin_ym",
            "por", "psr", "opm", "risky"]
    return df[keep].reset_index(drop=True)


METRICS = [  # (열, 이름, 낮을수록 '싸다'인가, 단위)
    ("por", "시가총액 ÷ 영업이익", True, "배"),
    ("psr", "시가총액 ÷ 매출", True, "배"),
    ("opm", "영업이익률", False, "%"),
    ("roe", "ROE", False, "%"),
]


def compare(df: pd.DataFrame, code: str) -> dict | None:
    if df is None or df.empty:
        return None
    me = df[df["code"] == code]
    if me.empty:
        return None
    me = me.iloc[0]
    if not me["sector"]:
        return {"sector_name": "", "rows": [], "n": 0, "fin_ym": me["fin_ym"]}
    peers = df[(df["sector"] == me["sector"]) & (df["code"] != code)]
    same_period = peers[peers["fin_ym"] == me["fin_ym"]]
    rows = []
    fin = me["sector"] in FINANCIAL
    for col, label, low_cheap, unit in METRICS:
        if fin and col in ("por", "psr", "opm"):
            continue
        mine = me[col]
        base = same_period if col in ("por", "psr") else peers           # 배수는 같은 기준월끼리
        vals = base[col].dropna()
        if col in ("por", "psr"):
            vals = vals[vals > 0]
        n = int(len(vals))
        med = float(vals.median()) if n >= MIN_PEERS else None
        diff = None
        if med and mine is not None and not pd.isna(mine) and col in ("por", "psr"):
            diff = (float(mine) / med - 1) * 100
        rows.append({"key": col, "label": label, "unit": unit, "low_cheap": low_cheap, "n": n, "median": med,
                     "mine": None if mine is None or pd.isna(mine) else float(mine), "diff": diff})
    return {"sector_name": me["sector_name"], "rows": rows, "n": int(len(peers)), "fin_ym": me["fin_ym"],
            "financial": fin, "op_income": me["op_income"], "sales": me["sales"]}


SORTS = {"mktcap": ("시가총액 큰 순", "mktcap_eok", False), "por": ("시총÷영업이익 낮은 순", "por", True),
         "roe": ("ROE 높은 순", "roe", False), "opm": ("영업이익률 높은 순", "opm", False), "name": ("이름순", "name", True)}
PRESETS = {
    "big_profit": ("대형·흑자", {"cap_min": 10000, "op_pos": "1"}),
    "roe15": ("ROE 15% 이상", {"roe_min": 15, "op_pos": "1"}),
    "cheap_vs_peer": ("업종보다 싸게", {"cheap": "1", "op_pos": "1"}),
}


def _num_arg(args, k):
    try:
        v = str(args.get(k) or "").replace(",", "").strip()
        return float(v) if v else None
    except ValueError:
        return None


def sector_medians(df: pd.DataFrame) -> pd.Series:
    pos = df[(df["por"] > 0) & (df["sector"] != "")]
    g = pos.groupby(["sector", "fin_ym"])["por"]
    med = g.median().where(g.count() >= MIN_PEERS)
    return med


def screen(df: pd.DataFrame, args) -> dict:
    """args: q, market, sector, cap_min, cap_max(억), roe_min, opm_min, por_max, op_pos, cheap, risky, sort, page."""
    if df is None or df.empty:
        return {"rows": [], "total": 0, "n_all": 0, "page": 1, "pages": 1}
    out = df.copy()
    q = str(args.get("q") or "").strip()
    if q:
        out = out[out["name"].str.contains(q, case=False, regex=False) | out["code"].str.startswith(q)]
    mk = args.get("market")
    if mk in ("KOSPI", "KOSDAQ"):
        out = out[out["market"] == mk]
    if args.get("sector"):
        out = out[out["sector"] == args.get("sector")]
    for k, col, op in (("cap_min", "mktcap_eok", "ge"), ("cap_max", "mktcap_eok", "le"), ("roe_min", "roe", "ge"),
                       ("opm_min", "opm", "ge"), ("por_max", "por", "le")):
        v = _num_arg(args, k)
        if v is not None:
            out = out[getattr(out[col], op)(v)]
    if args.get("op_pos"):
        out = out[out["op_income"] > 0]
    if args.get("cheap"):
        med = sector_medians(df)
        key = list(zip(out["sector"], out["fin_ym"]))
        m = [med.get(k) for k in key]
        out = out.assign(peer_por=m)
        out = out[(out["por"] > 0) & (out["por"] <= out["peer_por"] * 0.7)]
    if not args.get("risky"):
        out = out[~out["risky"]]
    label, col, asc = SORTS.get(args.get("sort") or "mktcap", SORTS["mktcap"])
    out = out.sort_values(col, ascending=asc, na_position="last")
    total = len(out)
    per = 30
    pages = max(1, math.ceil(total / per))
    try:
        page = min(max(1, int(args.get("page") or 1)), pages)
    except ValueError:
        page = 1
    rows = out.iloc[(page - 1) * per: page * per].to_dict("records")
    return {"rows": rows, "total": total, "n_all": len(df), "page": page, "pages": pages, "sort_label": label}


def sector_options(df: pd.DataFrame) -> list[tuple[str, str, int]]:
    if df is None or df.empty:
        return []
    g = df[df["sector"] != ""].groupby(["sector", "sector_name"]).size().reset_index(name="n")
    g["mk"] = g["sector"].str[0].map({"0": "코스피", "1": "코스닥"})
    return [(r.sector, f"{r.sector_name} ({r.mk}, {r.n})", int(r.n)) for r in g.assign(m0=g["sector"].str[0]).sort_values(["m0", "sector_name"]).itertuples()]
