#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-D 1h 전략 — 4h EMA50 필터 + 1h 볼린저밴드(20, 2σ) 돌파 (고정 TP +10% / SL -5%).

정의는 기존 백테스트(`projects/okx-futures-backtest/backtest_okx_round2.py` 의
`add_indicators`·`map_4h_to_1h`, `backtest_okx_round3.py` 의 `build_gd`,
`backtest_okx_exit.py` 의 `simulate_fixed` tp10_sl5)와 완전히 동일하게 맞췄다.

  * 4h 필터: 1h 봉 종가 시점(ts+1h)에 이미 마감된 가장 최근 4h 봉(마감 ts4+4h)의
             close > 4h EMA50(span=50, adjust=False) 이면 롱 허용, < 이면 숏 허용
  * 1h 진입: 볼린저밴드(20, 2σ, ddof=0) 상단을 1h 종가가 돌파 + 롱 허용 → 롱(+1)
             하단을 1h 종가가 돌파 + 숏 허용 → 숏(-1)
  * 신호는 t봉 종가 확정 시점에 계산하고, 진입은 t+1봉 시가(봇에서는 매시 정각+2분 시장가)
  * 청산은 진입가 기준 고정 TP +10% / SL -5% (보유 중 신호 무시), 1배 레버리지, 양방향
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BB_PERIOD = 20
BB_K = 2.0
FILTER_EMA_PERIOD = 50
TP_PCT = 10.0
SL_PCT = 5.0

DIR_LONG = 1
DIR_SHORT = -1

# 1h 봉 길이 (ms)
BAR_MS_1H = 60 * 60 * 1000
BAR_MS_4H = 4 * 60 * 60 * 1000


def compute_1h_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """1h 볼린저밴드(20, 2σ, 모표준편차 ddof=0) — 백테스트 add_indicators 와 동일."""
    out = df.copy()
    c = out["close"].astype(float)
    sma20 = c.rolling(BB_PERIOD).mean()
    sd20 = c.rolling(BB_PERIOD).std(ddof=0)
    out["sma20"] = sma20
    out["bb_upper"] = sma20 + BB_K * sd20
    out["bb_lower"] = sma20 - BB_K * sd20
    return out


def compute_4h_ema50(df4h: pd.DataFrame) -> pd.DataFrame:
    """4h EMA50 (span=50, adjust=False) — 백테스트 add_indicators 와 동일."""
    out = df4h.copy()
    out["ema50"] = out["close"].astype(float).ewm(span=FILTER_EMA_PERIOD, adjust=False).mean()
    return out


def map_4h_to_1h(df1h: pd.DataFrame, df4h: pd.DataFrame, col: str) -> np.ndarray:
    """1h 봉 종가 시점(ts+1h)에 이미 마감된 가장 최근 4h 봉(마감 ts4+4h)의 값을 매핑."""
    left = pd.DataFrame({"close_time": df1h["datetime"] + pd.Timedelta(hours=1)})
    right = pd.DataFrame({
        "end_time": df4h["datetime"] + pd.Timedelta(hours=4),
        "val": df4h[col].to_numpy(float),
    }).sort_values("end_time")
    merged = pd.merge_asof(left, right, left_on="close_time", right_on="end_time",
                           direction="backward", allow_exact_matches=True)
    assert len(merged) == len(df1h)
    return merged["val"].to_numpy(float)


def build_gd_signals(df1h: pd.DataFrame, df4h: pd.DataFrame) -> pd.DataFrame:
    """df1h·df4h(확정 봉만, datetime UTC)로부터 G-D 신호를 계산해 df1h 에 붙여 반환.

    반환 열: sma20, bb_upper, bb_lower, h4_close, h4_ema50, filter_bull, filter_bear, signal(+1/-1/0)
    """
    d1 = compute_1h_indicators(df1h.sort_values("datetime").reset_index(drop=True))
    d4 = compute_4h_ema50(df4h.sort_values("datetime").reset_index(drop=True))

    d1["h4_close"] = map_4h_to_1h(d1, d4, "close")
    d1["h4_ema50"] = map_4h_to_1h(d1, d4, "ema50")
    d1["filter_bull"] = d1["h4_close"] > d1["h4_ema50"]
    d1["filter_bear"] = d1["h4_close"] < d1["h4_ema50"]

    c = d1["close"].astype(float)
    long_cond = (d1["filter_bull"] & (c > d1["bb_upper"])).fillna(False).to_numpy(bool)
    short_cond = (d1["filter_bear"] & (c < d1["bb_lower"])).fillna(False).to_numpy(bool)

    sig = np.zeros(len(d1), dtype=np.int8)
    sig[long_cond] = 1
    sig[short_cond] = -1
    sig[long_cond & short_cond] = 0  # 백테스트 mk_sig 와 동일(동시 신호는 무시)
    d1["signal"] = sig
    return d1


def tp_sl_prices(direction: int, entry_px: float,
                 tp_pct: float = TP_PCT, sl_pct: float = SL_PCT) -> tuple[float, float]:
    """진입가 기준 고정 TP +10% / SL -5% 가격."""
    if direction == DIR_LONG:
        return entry_px * (1.0 + tp_pct / 100.0), entry_px * (1.0 - sl_pct / 100.0)
    if direction == DIR_SHORT:
        return entry_px * (1.0 - tp_pct / 100.0), entry_px * (1.0 + sl_pct / 100.0)
    raise ValueError(f"direction must be 1 or -1, got {direction!r}")


def check_bar_exit(direction: int, open_px: float, high: float, low: float,
                   tp_px: float, sl_px: float) -> tuple[str | None, float | None]:
    """한 봉 안에서 TP/SL 도달 판정 — 백테스트 simulate_fixed 와 동일한 순서.

    * 같은 봉에서 SL·TP 가 모두 닿으면 SL 먼저(보수적)
    * 시가가 레벨을 넘어서면 시가 체결(gap)
    반환: (reason, exit_px) — "SL_gap" | "SL" | "TP_gap" | "TP" | (None, None)
    """
    if direction == DIR_LONG:
        if open_px <= sl_px:
            return "SL_gap", open_px
        if low <= sl_px:
            return "SL", sl_px
        if open_px >= tp_px:
            return "TP_gap", open_px
        if high >= tp_px:
            return "TP", tp_px
    elif direction == DIR_SHORT:
        if open_px >= sl_px:
            return "SL_gap", open_px
        if high >= sl_px:
            return "SL", sl_px
        if open_px <= tp_px:
            return "TP_gap", open_px
        if low <= tp_px:
            return "TP", tp_px
    else:
        raise ValueError(f"direction must be 1 or -1, got {direction!r}")
    return None, None


def gross_return_pct(direction: int, entry_px: float, exit_px: float) -> float:
    """1배 선물 포지션의 가격 변동 수익률(%) — 백테스트 simulate_fixed 와 동일."""
    if direction == DIR_LONG:
        return (exit_px / entry_px - 1.0) * 100.0
    if direction == DIR_SHORT:
        return (1.0 - exit_px / entry_px) * 100.0
    raise ValueError(f"direction must be 1 or -1, got {direction!r}")
