#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OKX 선물 주문 수량·가격 계산 (공개 instruments API 의 ctVal·lotSz·minSz·tickSz 사용).

- 수량은 `lotSz` 배수로 **내림(초과 금지)**, `minSz` 미만이면 0(주문 안 함).
- 명목가치 = 수량(계약) × ctVal × 가격. 1배 레버리지 고정이므로 명목가치 ≤ 예산.
- 부동소수점 오차로 예산을 넘지 않도록 Decimal 로 계산.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, ROUND_UP

LEVERAGE = Decimal("1")


def _d(x) -> Decimal:
    return Decimal(str(x))


def calc_contracts(budget_usd, price, ct_val, lot_sz, min_sz,
                   leverage=1, max_mkt_sz=None) -> Decimal:
    """예산·가격·계약규격으로 주문 계약 수(Decimal)를 계산한다. 0이면 주문 불가."""
    lev = _d(leverage)
    if lev != LEVERAGE:
        raise ValueError("OKX Demo 봇은 1배 레버리지 고정입니다.")
    budget = _d(budget_usd)
    px = _d(price)
    ct = _d(ct_val)
    lot = _d(lot_sz)
    min_qty = _d(min_sz)
    if budget <= 0 or px <= 0 or ct <= 0 or lot <= 0 or min_qty <= 0:
        return Decimal("0")

    per_contract_notional = ct * px
    raw_qty = (budget * lev) / per_contract_notional
    steps = (raw_qty / lot).to_integral_value(rounding=ROUND_DOWN)
    qty = steps * lot
    if max_mkt_sz is not None and _d(max_mkt_sz) > 0 and qty > _d(max_mkt_sz):
        steps = (_d(max_mkt_sz) / lot).to_integral_value(rounding=ROUND_DOWN)
        qty = steps * lot
    if qty < min_qty:
        return Decimal("0")
    return qty


def fmt_qty(qty: Decimal) -> str:
    """OKX 주문 sz 문자열 (지수표기 없이, 불필요한 0 제거)."""
    q = Decimal(qty).normalize()
    if q == q.to_integral_value():
        return format(q.quantize(Decimal("1")), "f")
    return format(q, "f")


def notional_usd(qty, price, ct_val) -> float:
    return float(_d(qty) * _d(ct_val) * _d(price))


def round_to_tick(price, tick_sz, rounding: str = "down") -> Decimal:
    """가격을 tickSz 배수로 반올림. rounding: 'down' | 'up' | 'nearest'."""
    p = _d(price)
    t = _d(tick_sz)
    if t <= 0:
        raise ValueError("tick_sz must be > 0")
    if rounding == "down":
        mode = ROUND_DOWN
    elif rounding == "up":
        mode = ROUND_UP
    else:
        steps = (p / t).to_integral_value(rounding="ROUND_HALF_UP")
        return steps * t
    steps = (p / t).to_integral_value(rounding=mode)
    return steps * t


def fmt_px(px: Decimal, tick_sz) -> str:
    """tickSz 소수 자릿수에 맞춘 가격 문자열."""
    t = _d(tick_sz)
    places = max(0, -t.as_tuple().exponent)
    return format(_d(px).quantize(t), "f") if places >= 0 else format(_d(px), "f")
