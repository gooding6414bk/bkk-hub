"""모의투자(가상 매매) 계산. 실제 주문은 없다 — 이 보드 안의 기록일 뿐이다 (한국투자증권 주문 기능은 만들지도 부르지도 않는다).

값은 누를 때의 현재가(없으면 마지막 종가)로만 정한다. 원하는 값을 직접 넣게 하면 스스로를 속이기 쉬워서.
수수료·거래세를 실제처럼 뗀다. 산 이유(메모)를 꼭 남기게 해서 나중에 '판단'을 돌아볼 수 있게 한다.
"""
from __future__ import annotations

from dataclasses import dataclass, field

FEE = 0.00015          # 증권사 수수료 (사고팔 때 각각, 온라인 기준 어림)
SELL_TAX = 0.0020      # 증권거래세 2026년 — 코스피 0.05% + 농특세 0.15%, 코스닥 0.20%
CASH0 = 10_000_000     # 처음 가상 현금


@dataclass
class Position:
    code: str
    name: str
    qty: int = 0
    cost: float = 0.0          # 남은 주식의 산 값 합 (수수료 포함)
    realized: float = 0.0      # 판 것의 실현 손익 (수수료·세금 뺀 뒤)
    memos: list = field(default_factory=list)

    @property
    def avg(self) -> float:
        return self.cost / self.qty if self.qty else 0.0


def costs(side: str, qty: int, price: float) -> tuple[float, float]:
    amt = qty * price
    fee = round(amt * FEE)
    tax = round(amt * SELL_TAX) if side == "sell" else 0
    return fee, tax


def replay(trades: list[dict], cash0: float = CASH0) -> tuple[dict, float, list[str]]:
    """기록을 처음부터 다시 계산 → (종목별 Position, 남은 현금, 문제 목록)."""
    pos: dict[str, Position] = {}
    cash = float(cash0)
    problems = []
    for t in trades:
        p = pos.setdefault(t["code"], Position(t["code"], t.get("name") or t["code"]))
        qty, price = int(t["qty"]), float(t["price"])
        fee, tax = float(t.get("fee") or 0), float(t.get("tax") or 0)
        if t["side"] == "buy":
            cash -= qty * price + fee
            p.qty += qty
            p.cost += qty * price + fee
        else:
            if qty > p.qty:
                problems.append(f"{p.name}: 가진 것보다 많이 판 기록")
                qty = p.qty
            avg = p.avg
            cash += qty * price - fee - tax
            p.realized += qty * (price - avg) - fee - tax
            p.cost -= avg * qty
            p.qty -= qty
        if t.get("memo"):
            p.memos.append((t["side"], t.get("ts", ""), t["memo"]))
    return pos, cash, problems


def check(side: str, qty: int, price: float, cash: float, held: int) -> str | None:
    """주문 전 확인 — 문제가 있으면 문구."""
    if qty <= 0:
        return "수량은 1주 이상"
    if not price or price <= 0:
        return "가격을 알 수 없어 기록하지 않았습니다"
    fee, tax = costs(side, qty, price)
    if side == "buy" and qty * price + fee > cash:
        return f"가상 현금이 모자랍니다 (필요 {qty * price + fee:,.0f}원, 남은 {cash:,.0f}원)"
    if side == "sell" and qty > held:
        return f"가진 수량({held}주)보다 많이 팔 수 없습니다"
    return None


def summary(pos: dict, cash: float, prices: dict, cash0: float = CASH0) -> dict:
    """prices: {code: 현재가}. 평가액·손익(실현+평가)."""
    rows, value, unreal, realized = [], 0.0, 0.0, 0.0
    for p in pos.values():
        realized += p.realized
        if not p.qty:
            continue
        px = prices.get(p.code)
        v = p.qty * px if px else None
        u = v - p.cost if v is not None else None
        value += v or p.cost
        unreal += u or 0.0
        rows.append({"code": p.code, "name": p.name, "qty": p.qty, "avg": p.avg, "price": px, "value": v, "pnl": u,
                     "pnl_pct": (u / p.cost * 100) if u is not None and p.cost else None,
                     "memo": p.memos[-1][2] if p.memos else ""})
    total = cash + value
    return {"rows": rows, "cash": cash, "value": value, "total": total, "unreal": unreal, "realized": realized,
            "ret_pct": (total / cash0 - 1) * 100 if cash0 else None, "cash0": cash0}
