#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OKX Demo Trading 전용 — G-D 1h 스윙 봇 (4h EMA50 필터 + 1h 볼린저밴드 돌파 · TP +10% / SL -5%).

모드:
  --mode dry_run      공개 시세로 현재 신호·가상 주문만 출력 (인증 없음 · 주문 없음)  ← 기본값
  --mode paper_trade  OKX Demo Trading 모의계좌 시장가 주문 + TP/SL 부착 (x-simulated-trading: 1 강제)

강제 안전장치:
  * OKX Demo Trading 전용. 실전 거래 전환 플래그 없음.
  * 인증 요청은 모두 okx_client.DemoClient 를 거치며 x-simulated-trading: 1 헤더가 빠지면 요청 전에 거부.
  * 베이스 URL 고정(okx_client.OKX_REST_BASE), OKX_LIVE/OKX_BASE_URL 류 환경변수 설정 시 즉시 거부.
  * 레버리지 1배 고정. 전략 파라미터(EMA50·BB20·2σ·TP +10%·SL -5%)는 config 와 코드 상수 일치 강제.
  * 주문 수량은 공개 instruments API 의 ctVal·lotSz·minSz 로 내림 계산해 예산 상한을 넘지 않는다.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import gd_strategy as gd  # noqa: E402
import sizing  # noqa: E402
from okx_client import (  # noqa: E402
    OKXAPIError,
    PublicClient,
    DemoClient,
    SafetyError,
    SIMULATED_HEADER,
    SIMULATED_VALUE,
    assert_no_live_env,
)

CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state" / "state.json"
SMOKE_FLAG_PATH = ROOT / "smoke_test_flag.json"
KST = ZoneInfo("Asia/Seoul")

MODES = ("dry_run", "paper_trade")

# 신호봉 마감 후 이 시간 안에 실행됐을 때만 진입한다 ("t+1봉 시가 진입" 규칙에서 너무 늦지 않도록).
# cron 은 정각+2분 UTC → 보통 2분, Actions 지연을 감안해 20분까지 허용.
ENTRY_WINDOW_MS = 20 * 60 * 1000


# ──────────────────────────────────────────────────────────────────────────
# 공통 유틸
# ──────────────────────────────────────────────────────────────────────────

def now_kst_str() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def now_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def load_config(path: Path | None = None) -> dict:
    with open(path or CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def write_summary(md: str) -> None:
    """GitHub Actions Job Summary($GITHUB_STEP_SUMMARY)에 마크다운을 기록한다."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(md.rstrip() + "\n")
        except OSError as e:  # 요약 파일에 못 써도 작업은 계속
            print(f"[warn] GITHUB_STEP_SUMMARY 기록 실패: {e}", file=sys.stderr)
    print(md)


def enforce_safety(cfg: dict) -> None:
    """실행 전 강제 확인 — 하나라도 어긋나면 SafetyError 로 중단."""
    assert_no_live_env()

    s = cfg.get("strategy", {})
    if int(s.get("bb_period", 0)) != gd.BB_PERIOD or float(s.get("bb_k", 0)) != gd.BB_K:
        raise SafetyError("전략 BB 파라미터가 고정값(BB 20, 2σ)과 다릅니다.")
    if int(s.get("filter_ema_period", 0)) != gd.FILTER_EMA_PERIOD:
        raise SafetyError("전략 4h EMA 필터가 고정값(EMA50)과 다릅니다.")
    if float(s.get("tp_pct", 0)) != gd.TP_PCT or float(s.get("sl_pct", 0)) != gd.SL_PCT:
        raise SafetyError("전략 TP/SL 은 +10% / -5% 고정입니다.")
    if str(s.get("filter_tf", "")).upper() != "4H":
        raise SafetyError("필터 타임프레임은 4H 고정입니다.")

    e = cfg.get("execution", {})
    if int(e.get("leverage", 0)) != 1:
        raise SafetyError("OKX Demo 봇은 1배 레버리지 고정입니다.")
    if e.get("direction") != "both":
        raise SafetyError("양방향(both) 전략 고정입니다.")
    if e.get("ignore_signals_while_in_position") is not True:
        raise SafetyError("보유 중 신호 무시(고정 TP/SL만) 설정이 꺼져 있습니다.")

    instruments = cfg.get("instruments") or []
    if not instruments:
        raise SafetyError("대상 종목이 비어 있습니다.")
    for inst in instruments:
        if not str(inst).endswith("-USDT-SWAP"):
            raise SafetyError(f"대상 종목은 USDT 무기한 스왑(-USDT-SWAP)만 허용: {inst}")

    b = cfg.get("budget", {})
    total = float(b.get("total_usd_cap", 0))
    per = float(b.get("per_instrument_usd", 0))
    if total <= 0 or per <= 0:
        raise SafetyError("예산 상한(total_usd_cap·per_instrument_usd)이 올바르지 않습니다.")
    if per * len(instruments) > total + 1e-9:
        raise SafetyError(
            f"예산 상한 초과 설정: 종목당 ${per:,.2f} × {len(instruments)}종목 = ${per * len(instruments):,.2f} > 총 상한 ${total:,.2f}"
        )

    saf = cfg.get("safety", {})
    if saf.get("demo_only") is not True:
        raise SafetyError("safety.demo_only 가 true 가 아닙니다. 이 봇은 OKX Demo 전용입니다.")
    if saf.get("simulated_trading_header") != {SIMULATED_HEADER: SIMULATED_VALUE}:
        raise SafetyError(f"safety.simulated_trading_header 는 {{'{SIMULATED_HEADER}': '{SIMULATED_VALUE}'}} 고정입니다.")


def parse_inst_arg(arg: str, cfg: dict) -> list[str]:
    all_insts = list(cfg["instruments"])
    if arg == "all":
        return all_insts
    if arg not in all_insts:
        raise ValueError(f"--inst 는 all 또는 {all_insts} 중 하나여야 합니다.")
    return [arg]


def parse_candles(rows: list) -> pd.DataFrame:
    """OKX 캔들 응답 → 확정봉(confirm=1)만 DataFrame(시간 오름차순)."""
    recs = []
    for r in rows or []:
        if len(r) < 9 or str(r[8]) != "1":
            continue  # 진행 중(미확정) 봉 제외
        recs.append({
            "ts": int(r[0]),
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
        })
    if not recs:
        raise OKXAPIError("확정된 캔들(confirm=1)이 없습니다.")
    df = pd.DataFrame(recs).drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    df["datetime"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df


def build_snapshot(public, inst: str, cfg: dict) -> dict:
    """공개 시세로 1h/4h 캔들·지표·신호·현재가를 계산한다."""
    oc = cfg["okx"]
    df1 = parse_candles(public.get_candles(inst, oc["bar_1h"], int(oc["candle_limit"])))
    df4 = parse_candles(public.get_candles(inst, oc["bar_4h"], int(oc["candle_limit"])))
    if len(df1) < gd.BB_PERIOD + 2:
        raise OKXAPIError(f"{inst} 1h 캔들 부족: {len(df1)}봉")
    if len(df4) < gd.FILTER_EMA_PERIOD + 2:
        raise OKXAPIError(f"{inst} 4h 캔들 부족: {len(df4)}봉")
    sigdf = gd.build_gd_signals(df1, df4)
    ticker = public.get_ticker(inst)
    return {"inst": inst, "df1": df1, "df4": df4, "sigdf": sigdf,
            "last": sigdf.iloc[-1], "ticker": ticker}


def bar_summary(snap: dict) -> dict:
    last = snap["last"]
    bar_open = pd.Timestamp(last["datetime"])
    return {
        "inst": snap["inst"],
        "bar_ts": int(last["ts"]),
        "bar_open": bar_open,
        "bar_close": bar_open + pd.Timedelta(hours=1),
        "close": float(last["close"]),
        "sma20": float(last["sma20"]),
        "bb_upper": float(last["bb_upper"]),
        "bb_lower": float(last["bb_lower"]),
        "h4_close": float(last["h4_close"]),
        "h4_ema50": float(last["h4_ema50"]),
        "filter_bull": bool(last["filter_bull"]),
        "filter_bear": bool(last["filter_bear"]),
        "signal": int(last["signal"]),
        "last_px": float(snap["ticker"]["last"]),
        "ticker_ts": int(snap["ticker"].get("ts") or 0),
    }


def pct_b(close: float, lower: float, upper: float) -> float:
    width = upper - lower
    if width <= 0:
        return float("nan")
    return (close - lower) / width * 100.0


def signal_label(sig: int) -> str:
    return {1: "롱", -1: "숏", 0: "관망"}.get(int(sig), "?")


def signal_reason(bs: dict) -> str:
    sig = bs["signal"]
    if sig == 1:
        return "4h 롱 허용(4h 종가 > EMA50) + 1h 종가가 BB 상단 돌파"
    if sig == -1:
        return "4h 숏 허용(4h 종가 < EMA50) + 1h 종가가 BB 하단 이탈"
    if bs["filter_bull"]:
        gap = (bs["bb_upper"] - bs["close"]) / bs["close"] * 100.0
        return f"4h 필터 롱 허용이지만 1h 종가가 BB 상단 아래 (상단까지 {gap:+.2f}%)"
    if bs["filter_bear"]:
        gap = (bs["close"] - bs["bb_lower"]) / bs["close"] * 100.0
        return f"4h 필터 숏 허용이지만 1h 종가가 BB 하단 위 (하단까지 {gap:+.2f}%)"
    return "4h 종가 = EMA50 (필터 방향 없음)"


def filter_text(bs: dict) -> str:
    if bs["filter_bull"]:
        return f"롱 허용 ({bs['h4_close']:,.2f} > {bs['h4_ema50']:,.2f})"
    if bs["filter_bear"]:
        return f"숏 허용 ({bs['h4_close']:,.2f} < {bs['h4_ema50']:,.2f})"
    return f"없음 ({bs['h4_close']:,.2f} = {bs['h4_ema50']:,.2f})"


def tp_sl_strings(direction: int, entry_px: float, tick_sz) -> tuple[str, str, float, float]:
    """진입가 기준 TP +10% / SL -5% 를 tickSz 에 맞춰 반올림해 문자열로 반환."""
    tp, sl = gd.tp_sl_prices(direction, entry_px)
    # TP 는 진입가 쪽으로(체결 쉽게), SL 은 진입가 쪽으로(손실 제한 강하게) 반올림
    tp_r = sizing.round_to_tick(tp, tick_sz, "down" if direction == 1 else "up")
    sl_r = sizing.round_to_tick(sl, tick_sz, "up" if direction == 1 else "down")
    return sizing.fmt_px(tp_r, tick_sz), sizing.fmt_px(sl_r, tick_sz), float(tp_r), float(sl_r)


def fmt_num(x: float, nd: int = 2) -> str:
    return f"{x:,.{nd}f}"


# ──────────────────────────────────────────────────────────────────────────
# dry_run
# ──────────────────────────────────────────────────────────────────────────

def run_dry_run(cfg: dict, insts: list[str]) -> int:
    public = PublicClient()
    now_utc = datetime.now(timezone.utc)
    alloc = float(cfg["budget"]["per_instrument_usd"])

    md = [
        f"## 📊 OKX Demo 신호 점검 (dry_run) — {now_kst_str()} ({now_utc_str()})",
        "",
        "- 모드: **dry_run** — 공개 시세만 사용 (인증·주문 없음 · 실전/데모 주문 모두 없음)",
        f"- 전략: **G-D 1h** — 4h EMA50 필터 + 1h 볼린저밴드({gd.BB_PERIOD}, {gd.BB_K:g}σ) 돌파 · "
        f"고정 **TP +{gd.TP_PCT:g}% / SL −{gd.SL_PCT:g}%** · 1배 레버리지 · 양방향 · 보유 중 신호 무시",
        f"- 예산 상한: 종목당 ${alloc:,.0f} (총 ${float(cfg['budget']['total_usd_cap']):,.0f}) · 1배 레버리지",
        "- 기준 봉: 최근 **마감** 1h 봉 (OKX confirm=1 확정봉만 사용) · 진입 규칙: 신호봉 종가 → 다음 1h 봉 시가(매시 정각+2분 실행)",
        "",
        "### 신호 요약",
        "",
        "| 종목 | 현재가 (USDT) | 마감 1h 봉 (UTC) | 1h 종가 | 1h BB 상단 / 중단 / 하단 | 종가 위치 %B | 4h 필터 (마감 4h 봉 종가 vs EMA50) | 신호 |",
        "|---|---:|---|---:|---|---:|---|---|",
    ]
    details = []
    virt_rows = []

    for inst in insts:
        snap = build_snapshot(public, inst, cfg)
        bs = bar_summary(snap)
        inst_info = public.get_instruments(inst, demo=False)  # 공개(실전과 동일 규격) — 가상주문 규격용
        ct_val, lot_sz, min_sz, tick_sz = inst_info["ctVal"], inst_info["lotSz"], inst_info["minSz"], inst_info["tickSz"]

        age_min = (now_utc - bs["bar_close"].to_pydatetime()).total_seconds() / 60.0
        md.append(
            f"| {inst} | {fmt_num(bs['last_px'])} | {bs['bar_open'].strftime('%Y-%m-%d %H:%M')} | {fmt_num(bs['close'])} | "
            f"{fmt_num(bs['bb_upper'])} / {fmt_num(bs['sma20'])} / {fmt_num(bs['bb_lower'])} | {pct_b(bs['close'], bs['bb_lower'], bs['bb_upper']):.1f}% | "
            f"{filter_text(bs)} | **{signal_label(bs['signal'])}** |"
        )

        details.append(
            f"- **{inst}** — {signal_label(bs['signal'])}: {signal_reason(bs)}. "
            f"(마감 1h 봉 종료 후 {age_min:.0f}분 경과 · 1h 종가 {fmt_num(bs['close'])} · "
            f"BB 상단 {fmt_num(bs['bb_upper'])} / 하단 {fmt_num(bs['bb_lower'])})"
        )

        qty = sizing.calc_contracts(alloc, bs["last_px"], ct_val, lot_sz, min_sz,
                                    leverage=cfg["execution"]["leverage"], max_mkt_sz=inst_info.get("maxMktSz"))
        if qty > 0:
            qty_str = sizing.fmt_qty(qty)
            notional = sizing.notional_usd(qty, bs["last_px"], ct_val)
            if bs["signal"] != 0:
                tp_str, sl_str, _, _ = tp_sl_strings(bs["signal"], bs["last_px"], tick_sz)
                virt_rows.append(
                    f"| {inst} | **{signal_label(bs['signal'])} 진입** | {'매수' if bs['signal'] == 1 else '매도'} {qty_str}계약 | "
                    f"${notional:,.2f} | {fmt_num(bs['last_px'])} | {tp_str} | {sl_str} |"
                )
            else:
                tp_l, sl_l, _, _ = tp_sl_strings(1, bs["last_px"], tick_sz)
                tp_s, sl_s, _, _ = tp_sl_strings(-1, bs["last_px"], tick_sz)
                virt_rows.append(
                    f"| {inst} | 관망 — 주문 없음 | (규격 최대 {qty_str}계약) | ${notional:,.2f} | — | "
                    f"롱 {tp_l} / {sl_l} · 숏 {tp_s} / {sl_s} | — |"
                )
        else:
            virt_rows.append(f"| {inst} | — | 예산 ${alloc:,.0f} < 최소수량({min_sz}계약) — 주문 불가 | — | — | — | — |")

    md += ["", "### 판정 상세", ""] + details
    md += [
        "",
        "### 가상 주문 미리보기 (현재가 기준 · 실제 주문 아님)",
        "",
        "| 종목 | 신호 | 방향·수량 (예산 상한) | 명목가치 | 진입 기준가 | TP (+10%) | SL (−5%) |",
        "|---|---|---|---:|---:|---|---|",
    ] + virt_rows
    md += [
        "",
        "---",
        "- 이 실행은 `dry_run` 이며 OKX 인증·주문을 전혀 수행하지 않았습니다.",
        "- `paper_trade`(OKX Demo Trading 모의주문)는 GitHub Secrets 3개(`OKX_DEMO_API_KEY`, `OKX_DEMO_SECRET_KEY`, `OKX_DEMO_PASSPHRASE`) 등록 후에만 동작합니다.",
        "- 투자 조언이 아닌 과거 데이터 기반 신호 점검입니다. OKX Demo(모의투자) 전용이며 실제 자금과 무관합니다.",
    ]
    write_summary("\n".join(md))
    return 0


# ──────────────────────────────────────────────────────────────────────────
# paper_trade (OKX Demo Trading 전용)
# ──────────────────────────────────────────────────────────────────────────

def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            st = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                st.setdefault("positions", {})
                st.setdefault("trades", [])
                st.setdefault("last_signal_bar", {})
                return st
        except (OSError, ValueError):
            pass
    return {"positions": {}, "trades": [], "last_signal_bar": {}}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def get_secrets_from_env() -> tuple[str, str, str]:
    return (
        os.environ.get("OKX_DEMO_API_KEY", "") or "",
        os.environ.get("OKX_DEMO_SECRET_KEY", "") or "",
        os.environ.get("OKX_DEMO_PASSPHRASE", "") or "",
    )


def make_cl_ord_id(inst: str, tag: str, now_ms: int) -> str:
    """OKX clOrdId: 영문·숫자 최대 32자."""
    short = inst.split("-")[0].lower()
    return f"gd{tag}{short}{now_ms}"[:32]


def build_entry_order(inst: str, direction: int, qty_str: str, pos_mode: str,
                      tp_str: str, sl_str: str, cl_ord_id: str, attach_algo_cl_ord_id: str) -> dict:
    """진입 시장가 주문 + TP/SL(attachAlgoOrds, OCO) 부착 본문."""
    side = "buy" if direction == gd.DIR_LONG else "sell"
    body = {
        "instId": inst,
        "tdMode": "cross",
        "side": side,
        "ordType": "market",
        "sz": qty_str,
        "clOrdId": cl_ord_id,
        "attachAlgoOrds": [{
            "attachAlgoClOrdId": attach_algo_cl_ord_id,
            "tpTriggerPx": tp_str,
            "tpOrdPx": "-1",
            "tpTriggerPxType": "last",
            "slTriggerPx": sl_str,
            "slOrdPx": "-1",
            "slTriggerPxType": "last",
        }],
    }
    if pos_mode == "long_short_mode":
        body["posSide"] = "long" if direction == gd.DIR_LONG else "short"
    else:
        body["posSide"] = "net"
    return body


def parse_exchange_position(rows: list, inst: str) -> dict | None:
    """account/positions 응답에서 해당 종목의 순포지션을 읽는다 (net·long/short 모드 모두)."""
    for r in rows or []:
        if r.get("instId") != inst:
            continue
        try:
            pos = float(r.get("pos") or 0)
        except (TypeError, ValueError):
            continue
        if abs(pos) < 1e-12:
            continue
        ps = str(r.get("posSide") or "net").lower()
        if ps == "long":
            direction, sz = gd.DIR_LONG, abs(pos)
        elif ps == "short":
            direction, sz = gd.DIR_SHORT, abs(pos)
        else:
            direction, sz = (gd.DIR_LONG if pos > 0 else gd.DIR_SHORT), abs(pos)
        return {
            "dir": direction,
            "sz": sz,
            "avg_px": float(r.get("avgPx") or 0),
            "c_time": int(r.get("cTime") or 0),
            "pos_side": ps,
            "lever": r.get("lever"),
        }
    return None


def adopt_position(inst: str, ex: dict, tick_sz) -> dict:
    entry_px = ex["avg_px"]
    tp_str, sl_str, _, _ = tp_sl_strings(ex["dir"], entry_px, tick_sz)
    return {
        "dir": ex["dir"],
        "sz": sizing.fmt_qty(Decimal(str(ex["sz"]))),
        "entry_px": entry_px,
        "entry_ts_ms": int(ex["c_time"]),
        "tp_px": tp_str,
        "sl_px": sl_str,
        "ord_id": None,
        "source": "adopted_from_exchange",
        "note": "거래소 포지션에서 채택 (TP/SL 은 평균단가 기준 재계산)",
    }


def finalize_close(client: DemoClient, public, inst: str, sp: dict) -> dict:
    """거래소에서 포지션이 청산된 것을 확인하고 청산 사유·가격을 주문이력에서 찾아 기록한다."""
    entry_ts = int(sp.get("entry_ts_ms") or 0)
    direction = int(sp["dir"])
    entry_px = float(sp["entry_px"])
    exit_px = None
    exit_reason = "UNKNOWN"
    exit_ts = None

    # 1) 부착 TP/SL(OCO) 알고주문 이력 → 트리거 사유(tp/sl)와 트리거 가격
    try:
        hist = client.get_algo_history(inst, "oco", "effective")
        cands = [a for a in hist
                 if int(a.get("triggerTime") or 0) >= max(0, entry_ts - 60_000)
                 and str(a.get("state")) == "effective"]
        if cands:
            a = max(cands, key=lambda x: int(x.get("triggerTime") or 0))
            actual_side = str(a.get("actualSide") or "").lower()
            if actual_side == "tp":
                exit_reason = "TP"
            elif actual_side == "sl":
                exit_reason = "SL"
            if a.get("actualPx"):
                try:
                    exit_px = float(a["actualPx"])
                except ValueError:
                    pass
            exit_ts = int(a.get("triggerTime") or 0) or None
    except OKXAPIError:
        pass

    # 2) 체결 주문 이력 → 실제 평균 체결가
    try:
        hist = client.get_orders_history(inst, 50)
        close_side = "sell" if direction == gd.DIR_LONG else "buy"
        cands = [o for o in hist
                 if str(o.get("side")) == close_side
                 and str(o.get("state")) == "filled"
                 and int(o.get("ts") or 0) >= entry_ts]
        if cands:
            o = min(cands, key=lambda x: int(x.get("ts") or 0))
            try:
                avg = float(o.get("avgPx") or 0)
                if avg > 0:
                    exit_px = avg
            except ValueError:
                pass
            exit_ts = exit_ts or int(o.get("uTime") or o.get("ts") or 0) or None
    except OKXAPIError:
        pass

    # 3) 이력 조회 실패 시 현재가로 대체 (사유 불명)
    if exit_px is None:
        try:
            exit_px = float(public.get_ticker(inst)["last"])
            exit_reason = f"{exit_reason}(현재가 대체)"
        except Exception:  # noqa: BLE001
            exit_px = entry_px
            exit_reason = "UNKNOWN"

    gross = gd.gross_return_pct(direction, entry_px, exit_px)
    exit_time_utc = (datetime.fromtimestamp(exit_ts / 1000, timezone.utc).isoformat()
                     if exit_ts else None)
    return {
        "inst": inst,
        "direction": "long" if direction == gd.DIR_LONG else "short",
        "dir": direction,
        "sz": str(sp.get("sz")),
        "entry_px": entry_px,
        "exit_px": exit_px,
        "entry_ts_ms": entry_ts,
        "exit_ts_ms": exit_ts,
        "exit_time_utc": exit_time_utc,
        "exit_reason": exit_reason,
        "gross_return_pct": round(gross, 4),
        "signal_bar_ts": sp.get("signal_bar_ts"),
        "closed_detected_at_utc": datetime.now(timezone.utc).isoformat(),
    }


def wait_for_fill(client: DemoClient, inst: str, ord_id: str, tries: int = 5, sleep_s: float = 1.0) -> dict | None:
    od = None
    for i in range(tries):
        od = client.get_order(inst, ord_id)
        try:
            acc = float(od.get("accFillSz") or 0)
        except (TypeError, ValueError):
            acc = 0.0
        if str(od.get("state")) == "filled" or acc > 0:
            return od
        if i < tries - 1:
            time.sleep(sleep_s)
    return od


def process_instrument_paper(client: DemoClient, public, cfg: dict, inst: str,
                             state: dict, pos_mode: str, now_utc: datetime) -> tuple[dict, list[str]]:
    """한 종목의 paper_trade 1회 처리: 정합 → 보호주문 확인 → 신호 판정 → (필요 시) 진입 주문."""
    now_ms = int(now_utc.timestamp() * 1000)
    alloc = float(cfg["budget"]["per_instrument_usd"])
    leverage = int(cfg["execution"]["leverage"])
    mgn_mode = cfg["execution"].get("margin_mode", "cross")
    notes: list[str] = []

    inst_info = public.get_instruments(inst, demo=True)  # Demo 계좌 규격(tickSz 등)
    ct_val = inst_info["ctVal"]
    lot_sz = inst_info["lotSz"]
    min_sz = inst_info["minSz"]
    tick_sz = inst_info["tickSz"]
    max_mkt = inst_info.get("maxMktSz")

    # 레버리지 1배 강제 (Demo 계좌)
    client.set_leverage(inst, "1", mgn_mode)

    ex = parse_exchange_position(client.get_positions(inst), inst)
    sp = state["positions"].get(inst)

    # 1) 정합: 상태=보유 · 거래소=평탄 → 청산 확정
    if sp is not None and ex is None:
        trade = finalize_close(client, public, inst, sp)
        state["trades"].append(trade)
        state["trades"] = state["trades"][-200:]
        state["positions"].pop(inst, None)
        notes.append(
            f"- `{inst}` **청산 확인**: {trade['exit_reason']} · {trade['direction']} {trade['sz']}계약 · "
            f"{fmt_num(trade['entry_px'])} → {fmt_num(trade['exit_px'])} · 수익률 {trade['gross_return_pct']:+.2f}% (수수료 전)"
        )
        sp = None
    # 2) 상태=없음 · 거래소=보유 → 채택 (수동 주문·상태 유실 대비)
    elif sp is None and ex is not None:
        sp = adopt_position(inst, ex, tick_sz)
        state["positions"][inst] = sp
        notes.append(
            f"- `{inst}` 거래소에 데모 포지션 발견(상태 파일에 없음) → 채택: "
            f"{'롱' if sp['dir'] == gd.DIR_LONG else '숏'} {sp['sz']}계약 @ {fmt_num(sp['entry_px'])}, "
            f"기준 TP {sp['tp_px']} / SL {sp['sl_px']}"
        )
    # 3) 둘 다 있음 → 수량 동기화
    elif sp is not None and ex is not None:
        ex_sz = sizing.fmt_qty(Decimal(str(ex["sz"])))
        if sizing.fmt_qty(Decimal(str(sp["sz"]))) != ex_sz:
            notes.append(f"- `{inst}` 상태 수량 {sp['sz']} → 거래소 포지션 수량 {ex_sz} 로 동기화")
            sp["sz"] = ex_sz

    # 4) 보호주문(부착 TP/SL OCO) 확인 — 없으면 경고만 (중복 OCO 부착 금지)
    if sp is not None:
        try:
            pending = client.get_algo_pending(inst, "oco")
            sp["protection"] = "ok" if pending else "missing"
            if not pending:
                notes.append(
                    f"- ⚠️ `{inst}` 보유 중인데 대기 중인 TP/SL(OCO) 알고주문이 조회되지 않았습니다. "
                    "OKX 데모 앱에서 확인하세요. (중복 주문을 넣지 않도록 봇은 자동 조치하지 않습니다.)"
                )
        except OKXAPIError as e:
            notes.append(f"- ⚠️ `{inst}` 보호주문 조회 실패: {client.safe(e)}")

    # 5) 신호 계산 (공개 시세)
    snap = build_snapshot(public, inst, cfg)
    bs = bar_summary(snap)
    bar_ts = bs["bar_ts"]
    signal = bs["signal"]
    bar_close_ms = bar_ts + gd.BAR_MS_1H
    fresh = 0 <= (now_ms - bar_close_ms) < ENTRY_WINDOW_MS

    action: str
    if sp is not None:
        action = f"보유 중 ({'롱' if sp['dir'] == gd.DIR_LONG else '숏'} {sp['sz']}계약 · 진입 {fmt_num(float(sp['entry_px']))} · TP {sp['tp_px']} / SL {sp['sl_px']}) — 신호 무시"
    elif state["last_signal_bar"].get(inst) == bar_ts:
        action = "이미 처리한 신호봉 — 중복 진입 방지"
    elif signal == 0:
        action = "관망 (신호 없음)"
    elif not fresh:
        action = "신호 시효 지남(마감 후 20분 초과) — 건너뜀"
    else:
        ref_px = bs["last_px"]
        qty = sizing.calc_contracts(alloc, ref_px, ct_val, lot_sz, min_sz,
                                    leverage=leverage, max_mkt_sz=max_mkt)
        if qty <= 0:
            action = f"예산 ${alloc:,.0f} 대비 최소수량({min_sz}계약) 미달 — 건너뜀"
        else:
            qty_str = sizing.fmt_qty(qty)
            tp_str, sl_str, _, _ = tp_sl_strings(signal, ref_px, tick_sz)
            cl_id = make_cl_ord_id(inst, "e", now_ms)
            at_id = make_cl_ord_id(inst, "t", now_ms)
            body = build_entry_order(inst, signal, qty_str, pos_mode, tp_str, sl_str, cl_id, at_id)
            resp = client.place_order(body)
            d0 = resp[0] if resp else {}
            if str(d0.get("sCode", "")) != "0":
                raise OKXAPIError(f"{inst} 주문 거부: sCode={d0.get('sCode')} sMsg={d0.get('sMsg')}")
            ord_id = str(d0.get("ordId") or "")
            od = wait_for_fill(client, inst, ord_id)
            acc = 0.0
            if od is not None:
                try:
                    acc = float(od.get("accFillSz") or 0)
                except (TypeError, ValueError):
                    acc = 0.0
            if od is not None and acc > 0 and str(od.get("state")) == "filled":
                fill_sz = sizing.fmt_qty(Decimal(str(od.get("accFillSz"))))
                avg_px = float(od.get("avgPx") or 0) or ref_px
                # 주문에 부착된 TP/SL 트리거는 ref_px 기준 → 기록용은 실제 체결가 기준으로 다시 계산
                tp_att, sl_att = tp_str, sl_str
                tp_rec, sl_rec, _, _ = tp_sl_strings(signal, avg_px, tick_sz)
                entry_ts_ms = int(od.get("uTime") or od.get("ts") or now_ms)
                state["positions"][inst] = {
                    "dir": signal,
                    "sz": fill_sz,
                    "entry_px": avg_px,
                    "entry_ts_ms": entry_ts_ms,
                    "tp_px": tp_rec,
                    "sl_px": sl_rec,
                    "attach_tp_px": tp_att,
                    "attach_sl_px": sl_att,
                    "attach_ref_px": ref_px,
                    "ord_id": ord_id,
                    "cl_ord_id": cl_id,
                    "attach_algo_cl_ord_id": at_id,
                    "signal_bar_ts": bar_ts,
                    "opened_at_utc": now_utc.isoformat(),
                    "protection": "attached_on_entry",
                }
                sp = state["positions"][inst]
                action = (f"✅ **진입 체결**: {'롱' if signal == gd.DIR_LONG else '숏'} {fill_sz}계약 @ 평균 {fmt_num(avg_px)} · "
                          f"TP {tp_att} / SL {sl_att} 부착 (주문 {ord_id})")
            else:
                st = od.get("state") if od is not None else "?"
                notes.append(
                    f"- ⚠️ `{inst}` 주문 접수(ordId {ord_id}) 후 체결 확인 지연(state={st}). "
                    "다음 실행에서 거래소 포지션으로 동기화합니다."
                )
                action = "주문 접수 · 체결 확인 지연 (다음 실행에서 동기화)"

    state["last_signal_bar"][inst] = bar_ts

    row = dict(bs)
    row["action"] = action
    return row, notes


def run_paper_trade(cfg: dict, insts: list[str]) -> int:
    key, secret, passphrase = get_secrets_from_env()
    client = DemoClient(key, secret, passphrase)  # SafetyError → main 에서 처리
    public = PublicClient()
    state = load_state()
    now_utc = datetime.now(timezone.utc)
    acct = client.get_account_config()
    pos_mode = str(acct.get("posMode") or "net_mode")

    md = [
        f"## 🤖 OKX Demo 자동매매 (paper_trade) — {now_kst_str()} ({now_utc_str()})",
        "",
        "- 모드: **paper_trade (OKX Demo Trading 전용)** — 모든 인증 요청에 `x-simulated-trading: 1` 강제",
        f"- 계좌: Demo 계좌 · 포지션 모드 `{pos_mode}` · 계좌등급 `{acct.get('acctLv', '?')}` · 레버리지 1배 고정",
        f"- 전략: G-D 1h · TP +{gd.TP_PCT:g}% / SL −{gd.SL_PCT:g}% 부착 주문 · 보유 중 신호 무시",
        "",
        "### 처리 결과",
        "",
        "| 종목 | 현재가 | 마감 1h 봉(UTC) | 1h 종가 | BB 상단/하단 | 4h 필터 | 신호 | 처리 |",
        "|---|---:|---|---:|---|---|---|---|",
    ]
    all_notes: list[str] = []
    had_error = False

    for inst in insts:
        try:
            row, notes = process_instrument_paper(client, public, cfg, inst, state, pos_mode, now_utc)
            all_notes.extend(notes)
            md.append(
                f"| {inst} | {fmt_num(row['last_px'])} | {row['bar_open'].strftime('%Y-%m-%d %H:%M')} | {fmt_num(row['close'])} | "
                f"{fmt_num(row['bb_upper'])} / {fmt_num(row['bb_lower'])} | {filter_text(row)} | {signal_label(row['signal'])} | {row['action']} |"
            )
        except SafetyError:
            raise
        except OKXAPIError as e:
            had_error = True
            all_notes.append(f"- ❌ `{inst}` 오류: {client.safe(e)}")
            md.append(f"| {inst} | — | — | — | — | — | — | ❌ 오류: {client.safe(e)} |")
        except Exception as e:  # noqa: BLE001
            had_error = True
            all_notes.append(f"- ❌ `{inst}` 예기치 못한 오류: {type(e).__name__}: {client.safe(e)}")
            md.append(f"| {inst} | — | — | — | — | — | — | ❌ 오류: {type(e).__name__} |")

    state["last_run_utc"] = now_utc.isoformat()
    save_state(state)

    md += ["", "### 메모", ""] + (all_notes or ["- 특이사항 없음"])
    if state.get("positions"):
        md += ["", "### 추적 중인 데모 포지션", "",
               "| 종목 | 방향 | 수량 | 진입가 | TP | SL | 진입 시각(UTC) |",
               "|---|---|---:|---:|---|---|---|"]
        for inst, p in state["positions"].items():
            ts = p.get("entry_ts_ms")
            ts_txt = datetime.fromtimestamp(int(ts) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M") if ts else "—"
            md.append(
                f"| {inst} | {'롱' if int(p['dir']) == 1 else '숏'} | {p['sz']} | {fmt_num(float(p['entry_px']))} | "
                f"{p.get('tp_px', '—')} | {p.get('sl_px', '—')} | {ts_txt} |"
            )
    md += [
        "",
        "---",
        "- OKX Demo Trading(모의투자) 전용 실행입니다. 실전 계좌·실제 자금과 무관하며 투자 조언이 아닙니다.",
        "- 진입 주문에 TP/SL(attachAlgoOrds, OCO · 트리거 last · 주문가 시장가)이 함께 부착되어 거래소가 청산을 처리합니다.",
    ]
    write_summary("\n".join(md))
    return 1 if had_error else 0


# ──────────────────────────────────────────────────────────────────────────
# smoke test (smoke_test_flag.json 이 있을 때 paper_trade 모드에서만 1회 실행)
#   최소 수량 1회 진입(롱 시장가 + TP/SL 부착) → 2~3초 대기 → 체결·오더ID·포지션 로그
#   → 반대 방향 시장가로 즉시 청산 → 남은 algo 주문 취소 → 최종 포지션 0 확인
#   · state/state.json 은 건드리지 않는다 · 모든 인증 요청은 DemoClient(x-simulated-trading: 1) 경유
# ──────────────────────────────────────────────────────────────────────────

def _usdt_balance(client: DemoClient) -> dict:
    """Demo 계좌 USDT 잔고 스냅샷 (스모크 테스트 손익 확인용)."""
    out = {"totalEq": None, "usdt_eq": None, "usdt_cashBal": None}
    try:
        bal = client.get_balance()
        d = bal[0] if bal else {}
        if d.get("totalEq") not in (None, ""):
            out["totalEq"] = float(d["totalEq"])
        for c in d.get("details") or []:
            if str(c.get("ccy")) == "USDT":
                for k_src, k_dst in (("eq", "usdt_eq"), ("cashBal", "usdt_cashBal")):
                    if c.get(k_src) not in (None, ""):
                        out[k_dst] = float(c[k_src])
                break
    except (OKXAPIError, TypeError, ValueError):
        pass
    return out


def _order_log(od: dict | None) -> dict:
    """주문 응답에서 로그용 필드만 추린다 (시크릿 없음)."""
    keys = ("ordId", "clOrdId", "state", "side", "posSide", "tdMode", "sz", "accFillSz",
            "avgPx", "fillPx", "pnl", "fee", "feeCcy", "uTime", "fillTime")
    if not od:
        return {}
    return {k: od.get(k) for k in keys if od.get(k) is not None}


def _algo_log(rows: list) -> list[dict]:
    keys = ("algoId", "algoClOrdId", "ordType", "state", "side", "posSide", "sz",
            "tpTriggerPx", "slTriggerPx", "triggerTime")
    return [{k: a.get(k) for k in keys if a.get(k) is not None} for a in (rows or [])]


def _list_pending_algos(client: DemoClient, inst: str) -> list:
    """대기 중인 algo 주문(부착 TP/SL OCO 포함)을 ordType 별로 모아 중복 없이 돌려준다."""
    out = []
    seen = set()
    for ot in ("oco", "conditional"):
        try:
            rows = client.get_algo_pending(inst, ot) or []
        except OKXAPIError:
            rows = []
        for a in rows:
            aid = str(a.get("algoId") or a.get("algoClOrdId") or id(a))
            if aid in seen:
                continue
            seen.add(aid)
            out.append(a)
    return out


def run_smoke_test(cfg: dict, insts: list[str]) -> int:
    """OKX Demo 최소 수량 1회 진입 → 즉시 청산 스모크 테스트 (smoke_test_flag.json 존재 시에만)."""
    key, secret, passphrase = get_secrets_from_env()
    client = DemoClient(key, secret, passphrase)
    public = PublicClient()
    now_utc = datetime.now(timezone.utc)
    inst = "ETH-USDT-SWAP" if "ETH-USDT-SWAP" in insts else insts[0]

    md = [
        f"## 🧪 OKX Demo 스모크 테스트 (최소 수량 1회 진입 → 즉시 청산) — {now_kst_str()} ({now_utc_str()})",
        "",
    ]

    def finish(ok: bool) -> int:
        verdict = ("✅ **성공** — 진입·청산 체결, 최종 포지션 0, 대기 algo 주문 0" if ok
                   else "❌ **실패/미완료** — 위 로그 확인")
        md.extend(["", "---", f"- 판정: {verdict}", ""])
        write_summary("\n".join(md))
        return 0 if ok else 1

    acct = client.get_account_config()
    pos_mode = str(acct.get("posMode") or "net_mode")
    info = public.get_instruments(inst, demo=True)
    ct_val, lot_sz, min_sz, tick_sz = (str(info["ctVal"]), str(info["lotSz"]),
                                       str(info["minSz"]), str(info["tickSz"]))
    min_sz_dec = Decimal(min_sz)
    min_sz_eth = min_sz_dec * Decimal(ct_val)
    md += [
        f"- 종목: **{inst}** · Demo 계좌등급 `{acct.get('acctLv')}` · 포지션 모드 `{pos_mode}` · 레버리지 1배(cross)",
        f"- 실제 규격 조회(`/api/v5/public/instruments`, Demo): `ctVal={ct_val}` · `lotSz={lot_sz}` · `minSz={min_sz}` · `tickSz={tick_sz}`",
        f"- 사용 수량: **`sz={sizing.fmt_qty(min_sz_dec)}` 계약 = {min_sz_eth.normalize():f} ETH** (실제 `minSz` 최소 수량)",
        "- 인증 요청은 전부 `DemoClient` 경유 · `x-simulated-trading: 1` 헤더 강제 (실전 주문 불가)",
        "",
    ]

    # 0) 사전 점검: 기존 포지션이 있으면 건드리지 않고 중단. 포지션 없는 orphan algo 는 정리.
    client.set_leverage(inst, "1", "cross")
    pos_before = parse_exchange_position(client.get_positions(inst), inst)
    if pos_before is not None:
        md.append(
            f"- ⛔ 사전 중단: 이미 `{inst}` Demo 포지션이 있습니다 — "
            f"{'롱' if pos_before['dir'] == gd.DIR_LONG else '숏'} {pos_before['sz']}계약 @ {fmt_num(pos_before['avg_px'])}. "
            "기존 포지션을 건드리지 않기 위해 테스트를 수행하지 않았습니다."
        )
        return finish(False)
    stale = _list_pending_algos(client, inst)
    if stale:
        md.append(f"- 사전 정리: 포지션 없이 남아 있는 algo 주문 {len(stale)}건 취소 시도 — `{json.dumps(_algo_log(stale), ensure_ascii=False)}`")
        ids = [{"instId": inst, "algoId": str(a.get("algoId"))} for a in stale if a.get("algoId")]
        if ids:
            try:
                client.cancel_algo_orders(ids)
            except OKXAPIError as e:
                md.append(f"  - 사전 algo 취소 오류: {client.safe(e)}")
            time.sleep(1.0)
        md.append(f"- 사전 정리 후 대기 algo 주문 수: {len(_list_pending_algos(client, inst))}")

    bal_before = _usdt_balance(client)
    ref_px = float(public.get_ticker(inst)["last"])

    # 1) 진입 주문: 롱 시장가 · 최소 수량 · TP +10% / SL -5% 부착(OCO)
    now_ms = int(time.time() * 1000)
    qty_str = sizing.fmt_qty(min_sz_dec)
    tp_str, sl_str, _, _ = tp_sl_strings(gd.DIR_LONG, ref_px, tick_sz)
    cl_id = make_cl_ord_id(inst, "se", now_ms)
    at_id = make_cl_ord_id(inst, "sa", now_ms)
    body = build_entry_order(inst, gd.DIR_LONG, qty_str, pos_mode, tp_str, sl_str, cl_id, at_id)
    md += [
        "",
        "### 1) 진입 (롱 시장가 · 최소 수량 · TP/SL 부착)",
        "",
        f"- 참고가: {fmt_num(ref_px)} (`ticker.last`) · 부착 TP {tp_str} (+10%) / SL {sl_str} (−5%) · `clOrdId={cl_id}`",
    ]
    resp = []
    try:
        resp = client.place_order(body)
    except OKXAPIError as e:
        md.append(f"- ❌ 진입 주문 오류: {client.safe(e)}")
        md.append(f"- 현재 거래소 포지션: `{json.dumps(client.get_positions(inst), ensure_ascii=False)}")
        md.append(f"- 현재 대기 algo 주문: `{json.dumps(_algo_log(_list_pending_algos(client, inst)), ensure_ascii=False)}`")
        return finish(False)
    d0 = resp[0] if resp else {}
    entry_ord_id = str(d0.get("ordId") or "")
    md.append(f"- 진입 주문 응답: `sCode={d0.get('sCode')}` `sMsg={d0.get('sMsg')}` · **ordId `{entry_ord_id}`** · clOrdId `{d0.get('clOrdId')}`")
    if str(d0.get("sCode", "")) != "0" or not entry_ord_id:
        return finish(False)

    # 2) 2~3초 대기 후 체결 확인
    time.sleep(2.0)
    entry_od = wait_for_fill(client, inst, entry_ord_id, tries=5, sleep_s=1.0) or {}
    md += [
        "",
        "### 2) 진입 체결 확인 (2초 대기 후 조회)",
        "",
        f"- 주문 조회: `{json.dumps(_order_log(entry_od), ensure_ascii=False)}`",
    ]
    entry_filled_raw = str(entry_od.get("accFillSz") or "0")
    entry_filled = Decimal(entry_filled_raw or "0")
    entry_avg_px = float(entry_od.get("avgPx") or 0)
    ex_after_entry = parse_exchange_position(client.get_positions(inst), inst)
    if entry_filled <= 0 and ex_after_entry is not None:
        entry_filled = Decimal(str(ex_after_entry["sz"]))
        entry_avg_px = entry_avg_px or float(ex_after_entry["avg_px"])
    if entry_filled <= 0:
        md.append(f"- ❌ 진입 미체결 (state `{entry_od.get('state')}`) — 청산할 포지션이 없습니다.")
        return finish(False)
    total_fee = 0.0
    try:
        total_fee += float(entry_od.get("fee") or 0)
    except (TypeError, ValueError):
        pass
    md.append(
        f"- **진입 체결**: state `{entry_od.get('state')}` · 수량 `{entry_filled_raw}`계약 · 평균 체결가 **{fmt_num(entry_avg_px)}** · "
        f"ordId `{entry_ord_id}`"
    )
    md.append("- 거래소 포지션: " + (
        f"{'롱' if ex_after_entry['dir'] == gd.DIR_LONG else '숏'} {ex_after_entry['sz']}계약 @ {fmt_num(ex_after_entry['avg_px'])} "
        f"(posSide `{ex_after_entry['pos_side']}`)" if ex_after_entry is not None else "없음"))
    pending_entry = _list_pending_algos(client, inst)
    md.append(f"- 부착 TP/SL 대기 algo 주문: {len(pending_entry)}건 — `{json.dumps(_algo_log(pending_entry), ensure_ascii=False)}`")

    # 3) 즉시 청산: 반대 방향(매도) 시장가
    close_sz_str = sizing.fmt_qty(entry_filled)
    close_cl_id = make_cl_ord_id(inst, "sc", int(time.time() * 1000))
    close_body = {
        "instId": inst,
        "tdMode": "cross",
        "side": "sell",
        "ordType": "market",
        "sz": close_sz_str,
        "clOrdId": close_cl_id,
    }
    if pos_mode == "long_short_mode":
        # OKX long/short 모드는 reduceOnly 미지원 → 반대 side + 같은 posSide(롱 청산 전용)
        close_body["posSide"] = "long"
        close_note = "long/short 모드 — side=sell, posSide=long (롱 청산 전용)"
    else:
        close_body["posSide"] = "net"
        close_body["reduceOnly"] = True
        close_note = "net 모드 — reduceOnly=true"
    md += [
        "",
        "### 3) 즉시 청산 (반대 방향 시장가)",
        "",
        f"- 청산 주문: side `sell` · ordType `market` · sz `{close_sz_str}`계약 · {close_note} · clOrdId `{close_cl_id}`",
    ]
    cresp = []
    try:
        cresp = client.place_order(close_body)
    except OKXAPIError as e:
        md.append(f"- ❌ 청산 주문 오류: {client.safe(e)}")
    cd0 = cresp[0] if cresp else {}
    close_ord_id = str(cd0.get("ordId") or "")
    md.append(f"- 청산 주문 응답: `sCode={cd0.get('sCode')}` `sMsg={cd0.get('sMsg')}` · **ordId `{close_ord_id}`** · clOrdId `{cd0.get('clOrdId')}`")
    close_od: dict = {}
    if str(cd0.get("sCode", "")) != "0" or not close_ord_id:
        md.append("- ❌ 청산 주문이 거부되었습니다 — 잔여 포지션/대기 주문을 아래에서 확인합니다.")
    else:
        time.sleep(2.0)
        close_od = wait_for_fill(client, inst, close_ord_id, tries=5, sleep_s=1.0) or {}
        md.append(f"- 청산 체결 조회: `{json.dumps(_order_log(close_od), ensure_ascii=False)}`")
        try:
            total_fee += float(close_od.get("fee") or 0)
        except (TypeError, ValueError):
            pass

    # 4) 최종 확인: 포지션 0, 대기 algo 0 (남으면 취소)
    ex_final = None
    for _ in range(6):
        ex_final = parse_exchange_position(client.get_positions(inst), inst)
        if ex_final is None:
            break
        time.sleep(1.0)
    md += ["", "### 4) 최종 확인", ""]
    md.append("- 최종 거래소 포지션: " + (
        "**없음 (0)**" if ex_final is None else
        f"⚠️ 잔여 {'롱' if ex_final['dir'] == gd.DIR_LONG else '숏'} {ex_final['sz']}계약 @ {fmt_num(ex_final['avg_px'])}"))

    pending_final = _list_pending_algos(client, inst)
    md.append(f"- 청산 직후 대기 algo 주문: {len(pending_final)}건 — `{json.dumps(_algo_log(pending_final), ensure_ascii=False)}`")
    if pending_final:
        ids = [{"instId": inst, "algoId": str(a.get("algoId"))} for a in pending_final if a.get("algoId")]
        if ids:
            try:
                cancel_resp = client.cancel_algo_orders(ids)
                md.append(f"- 남은 algo 주문 {len(ids)}건 취소 응답: `{json.dumps(cancel_resp, ensure_ascii=False)}`")
            except OKXAPIError as e:
                md.append(f"- ❌ algo 주문 취소 오류: {client.safe(e)}")
            time.sleep(1.0)
        pending_final = _list_pending_algos(client, inst)
        md.append(f"- 취소 후 대기 algo 주문 수: {len(pending_final)}")

    # 5) 손익 (Demo USDT)
    pnl_close = None
    if close_od.get("pnl") not in (None, ""):
        try:
            pnl_close = float(close_od.get("pnl"))
        except (TypeError, ValueError):
            pnl_close = None
    bal_after = _usdt_balance(client)
    delta_eq = (bal_after["usdt_eq"] - bal_before["usdt_eq"]
                if (bal_after.get("usdt_eq") is not None and bal_before.get("usdt_eq") is not None) else None)
    delta_cash = (bal_after["usdt_cashBal"] - bal_before["usdt_cashBal"]
                  if (bal_after.get("usdt_cashBal") is not None and bal_before.get("usdt_cashBal") is not None) else None)
    close_avg = float(close_od.get("avgPx") or 0)
    price_ret = gd.gross_return_pct(gd.DIR_LONG, entry_avg_px, close_avg) if close_avg > 0 else None
    md += [
        "",
        "### 5) 실현 손익 (Demo USDT)",
        "",
        f"- 진입 평균가 {fmt_num(entry_avg_px)} → 청산 평균가 {fmt_num(close_avg) if close_avg > 0 else '—'}"
        + (f" (가격 변동 {price_ret:+.4f}%)" if price_ret is not None else ""),
        (f"- 청산 주문 손익(`pnl`): {pnl_close:+.6f} USDT" if pnl_close is not None
         else "- 청산 주문 손익(`pnl`): 응답에 없음"),
        f"- 거래 수수료 합계(진입+청산): {total_fee:+.6f} USDT",
        (f"- USDT 잔고 변화: eq {delta_eq:+.6f} · cashBal {delta_cash:+.6f} USDT"
         if (delta_eq is not None and delta_cash is not None) else "- USDT 잔고 변화: 조회 실패"),
        f"- 잔고 스냅샷: 전 `{json.dumps(bal_before, ensure_ascii=False)}` → 후 `{json.dumps(bal_after, ensure_ascii=False)}`",
    ]

    entry_ok = (entry_filled > 0 and str(entry_od.get("state")) in ("filled", "partially_filled"))
    close_filled = str(close_od.get("accFillSz") or "0") not in ("", "0") and Decimal(str(close_od.get("accFillSz") or "0")) > 0
    ok = bool(entry_ok and close_filled and ex_final is None and not pending_final)
    return finish(ok)


# ──────────────────────────────────────────────────────────────────────────
# 엔트리포인트
# ──────────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="OKX Demo Trading 전용 G-D 1h 스윙 봇")
    ap.add_argument("--mode", choices=MODES, default="dry_run",
                    help="dry_run(기본, 공개 시세만) | paper_trade(OKX Demo 모의주문)")
    ap.add_argument("--inst", default="all", help="all | config.json instruments 중 하나 (현재 ETH-USDT-SWAP)")
    args = ap.parse_args(argv)

    try:
        cfg = load_config()
        enforce_safety(cfg)
        insts = parse_inst_arg(args.inst, cfg)

        if args.mode == "dry_run":
            return run_dry_run(cfg, insts)
        if SMOKE_FLAG_PATH.exists():
            # 1회성 최소 수량 스모크 테스트 (smoke_test_flag.json 이 있을 때만 · paper_trade 에서만)
            return run_smoke_test(cfg, insts)
        return run_paper_trade(cfg, insts)

    except SafetyError as e:
        write_summary(
            f"## ⛔ 안전장치 차단\n\n- 실행 시각: {now_kst_str()}\n- 모드: {args.mode}\n- 사유: {e}\n"
        )
        return 2
    except OKXAPIError as e:
        write_summary(
            f"## ❌ OKX API 오류\n\n- 실행 시각: {now_kst_str()}\n- 모드: {args.mode}\n- 오류: {e}\n"
        )
        return 1
    except Exception as e:  # noqa: BLE001
        write_summary(
            f"## ❌ 실행 오류\n\n- 실행 시각: {now_kst_str()}\n- 모드: {args.mode}\n- 오류: {type(e).__name__}: {e}\n"
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
