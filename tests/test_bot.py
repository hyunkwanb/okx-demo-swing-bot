#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""오프라인 단위 테스트 (네트워크·OKX 계정 접근 없음).

  1) x-simulated-trading: 1 헤더 강제 확인 (헤더 없음/값 변조/실전 환경변수 시 거부)
  2) G-D 롱/숏 신호 계산이 기존 백테스트와 일치 (fixture = 365일 백테스트 데이터 tail + 기대값)
  3) TP +10% / SL -5% 트리거 계산 (백테스트 simulate_fixed 와 같은 SL 우선·갭 체결 규칙)
  4) ctVal / lotSz / minSz 수량 계산 (내림, 예산 초과 금지)

실행: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).resolve().parent / "fixtures"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import bot  # noqa: E402
import gd_strategy as gd  # noqa: E402
import sizing  # noqa: E402
import okx_client as oc  # noqa: E402
from okx_client import SafetyError, DemoClient, assert_demo_headers  # noqa: E402

INSTS = ("BTC-USDT-SWAP", "ETH-USDT-SWAP")


def load_fixture_prices(inst: str, tf: str) -> pd.DataFrame:
    df = pd.read_csv(FIX / f"{inst}_{tf}_tail.csv")
    df["datetime"] = pd.to_datetime(df["datetime"], utc=True)
    return df


def fixture_candle_rows(inst: str, tf: str) -> list:
    """fixture CSV → OKX candles 응답 형식([[ts,o,h,l,c,vol,volCcy,volCcyQuote,confirm], ...])."""
    df = load_fixture_prices(inst, tf)
    rows = []
    # OKX 는 최신 봉이 앞에 오는 내림차순으로 준다 (봇이 정렬하므로 순서 자체는 무관)
    for r in df.sort_values("ts", ascending=False).itertuples(index=False):
        rows.append([str(int(r.ts)), str(r.open), str(r.high), str(r.low), str(r.close),
                     "0", "0", "0", "1"])
    # 진행 중(미확정) 봉 1개를 맨 앞에 끼워 confirm=0 봉이 제외되는지도 함께 확인
    last_ts = int(df["ts"].max()) + 3_600_000
    rows.insert(0, [str(last_ts), "1", "999999", "0.0001", "1", "0", "0", "0", "0"])
    return rows


def load_specs() -> dict:
    return json.loads((FIX / "instrument_specs.json").read_text(encoding="utf-8"))


class FakePublic:
    """네트워크 대신 fixture 를 돌려주는 공개 시세 클라이언트."""

    def __init__(self):
        self.specs = load_specs()

    def get_candles(self, inst_id, bar, limit=300):
        tf = "1H" if bar.upper().startswith("1") else "4H"
        return fixture_candle_rows(inst_id, tf)

    def get_ticker(self, inst_id):
        px = {"BTC-USDT-SWAP": "46375.10", "ETH-USDT-SWAP": "1489.11"}[inst_id]
        return {"instId": inst_id, "last": px, "ts": "1798036800000"}

    def get_instruments(self, inst_id, demo=False):
        return self.specs["demo" if demo else "production"][inst_id]


def base_cfg() -> dict:
    return bot.load_config(ROOT / "config.json")


# ──────────────────────────────────────────────────────────────────────────
# 1) x-simulated-trading: 1 헤더 강제
# ──────────────────────────────────────────────────────────────────────────

class TestSimulatedTradingHeader(unittest.TestCase):

    def test_demo_headers_include_simulated_header(self):
        c = DemoClient("key1234", "secret1234", "pass1234")
        h = c._build_headers("GET", "/api/v5/account/config", "")
        self.assertEqual(h[oc.SIMULATED_HEADER], "1")
        assert_demo_headers(h)  # 예외 없음

    def test_assert_demo_headers_rejects_missing_or_modified(self):
        for bad in ({}, {"x-simulated-trading": "0"}, {"x-simulated-trading": ""},
                    {"x-simulated-trading": "true"}, {"X-Simulated-Trading": "2"}):
            with self.subTest(bad=bad):
                with self.assertRaises(SafetyError):
                    assert_demo_headers(bad)

    def test_request_refuses_when_header_missing_without_network(self):
        c = DemoClient("key1234", "secret1234", "pass1234")
        sent = []

        def fake_send(method, url, **kwargs):
            sent.append((method, url, kwargs))
            raise AssertionError("헤더가 잘못된 요청은 네트워크로 나가면 안 됩니다")

        c._send = fake_send
        # 헤더 조립을 변조(헤더 제거 / 값 0)해도 request() 가 전송 직전에 막아야 한다
        for tampered in ({"OK-ACCESS-KEY": "k"}, {"x-simulated-trading": "0"}):
            with self.subTest(tampered=tampered):
                with mock.patch.object(c, "_build_headers", return_value=dict(tampered)):
                    with self.assertRaises(SafetyError):
                        c.request("GET", "/api/v5/account/config")
        self.assertEqual(sent, [])

    def test_request_passes_simulated_header_when_valid(self):
        c = DemoClient("key1234", "secret1234", "pass1234")
        captured = {}

        class Resp:
            status_code = 200

            def json(self):
                return {"code": "0", "data": [{"posMode": "net_mode"}], "msg": ""}

        def fake_send(method, url, headers=None, **kwargs):
            captured.update({"method": method, "url": url, "headers": headers})
            return Resp()

        c._send = fake_send
        out = c.request("GET", "/api/v5/account/config")
        self.assertEqual(out[0]["posMode"], "net_mode")
        self.assertEqual(captured["headers"]["x-simulated-trading"], "1")
        self.assertTrue(captured["url"].startswith("https://openapi.okx.com/api/v5/account/config"))

    def test_signature_is_hmac_sha256_base64(self):
        sig = oc.sign_request("secret", "2026-12-23T14:00:00.000Z", "GET", "/api/v5/account/config", "")
        import base64
        import hashlib
        import hmac
        expect = base64.b64encode(hmac.new(b"secret", b"2026-12-23T14:00:00.000ZGET/api/v5/account/config",
                                           hashlib.sha256).digest()).decode()
        self.assertEqual(sig, expect)

    def test_live_env_vars_are_refused(self):
        for name, val in (("OKX_LIVE", "1"), ("OKX_LIVE_TRADING", "true"),
                          ("OKX_BASE_URL", "https://evil.example.com"), ("OKX_REST_BASE", "https://evil.example.com"),
                          ("OKX_SIMULATED_TRADING", "0")):
            with self.subTest(name=name):
                with mock.patch.dict(os.environ, {name: val}, clear=False):
                    with self.assertRaises(SafetyError):
                        DemoClient("key1234", "secret1234", "pass1234")
                    with self.assertRaises(SafetyError):
                        bot.enforce_safety(base_cfg())

    def test_base_url_must_be_okx_https(self):
        for bad in ("http://openapi.okx.com", "https://evil.example.com", "https://okx.com.evil.net"):
            with self.subTest(bad=bad):
                with self.assertRaises(SafetyError):
                    oc.enforce_base_url(bad)
        for good in ("https://openapi.okx.com", "https://www.okx.com"):
            oc.enforce_base_url(good)

    def test_missing_secrets_refused(self):
        with mock.patch.dict(os.environ, {"OKX_DEMO_API_KEY": "", "OKX_DEMO_SECRET_KEY": "",
                                          "OKX_DEMO_PASSPHRASE": ""}, clear=False):
            with self.assertRaises(SafetyError):
                bot.run_paper_trade(base_cfg(), list(base_cfg()["instruments"]))

    def test_config_safety_tampering_refused(self):
        cfg = base_cfg()
        bot.enforce_safety(cfg)  # 원본은 통과
        cases = []
        c = json.loads(json.dumps(cfg)); c["safety"]["demo_only"] = False; cases.append(("demo_only", c))
        c = json.loads(json.dumps(cfg)); c["safety"]["simulated_trading_header"] = {"x-simulated-trading": "0"}; cases.append(("header", c))
        c = json.loads(json.dumps(cfg)); c["strategy"]["tp_pct"] = 20.0; cases.append(("tp", c))
        c = json.loads(json.dumps(cfg)); c["strategy"]["sl_pct"] = 10.0; cases.append(("sl", c))
        c = json.loads(json.dumps(cfg)); c["execution"]["leverage"] = 3; cases.append(("leverage", c))
        c = json.loads(json.dumps(cfg)); c["budget"]["per_instrument_usd"] = 800.0; cases.append(("budget_cap", c))
        c = json.loads(json.dumps(cfg)); c["instruments"] = ["BTC-USDT"]; cases.append(("inst", c))
        for name, bad in cases:
            with self.subTest(case=name):
                with self.assertRaises(SafetyError):
                    bot.enforce_safety(bad)

    def test_dry_run_never_constructs_demo_client(self):
        cfg = base_cfg()
        buf = io.StringIO()
        with mock.patch.object(bot, "PublicClient", FakePublic), \
                mock.patch.object(bot, "DemoClient", side_effect=AssertionError("dry_run 에서 DemoClient 금지")), \
                contextlib.redirect_stdout(buf):
            rc = bot.run_dry_run(cfg, insts=list(cfg["instruments"]))
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("dry_run", out)
        # 2026-12-24: 총 $500 · ETH-USDT-SWAP 단독 집중 설정
        self.assertEqual(cfg["instruments"], ["ETH-USDT-SWAP"])
        self.assertEqual(float(cfg["budget"]["total_usd_cap"]), 500.0)
        self.assertEqual(float(cfg["budget"]["per_instrument_usd"]), 500.0)
        self.assertIn("ETH-USDT-SWAP", out)
        self.assertNotIn("BTC-USDT-SWAP", out)
        self.assertIn("$500", out)


# ──────────────────────────────────────────────────────────────────────────
# 2) G-D 신호가 기존 백테스트와 일치
# ──────────────────────────────────────────────────────────────────────────

class TestGDSignalParity(unittest.TestCase):

    def test_matches_backtest_expected_rows(self):
        exp = json.loads((FIX / "expected_signals.json").read_text(encoding="utf-8"))
        for inst in INSTS:
            with self.subTest(inst=inst):
                df1 = load_fixture_prices(inst, "1H")
                df4 = load_fixture_prices(inst, "4H")
                out = gd.build_gd_signals(df1, df4)
                rows = exp["instruments"][inst]["rows"]
                tail = out.tail(len(rows)).reset_index(drop=True)
                self.assertEqual([int(x) for x in tail["ts"]], [int(r["ts"]) for r in rows])
                self.assertEqual([int(x) for x in tail["signal"]], [int(r["signal"]) for r in rows])
                for col, tol in (("close", 1e-9), ("sma20", 1e-9), ("bb_upper", 1e-9), ("bb_lower", 1e-9),
                                 ("h4_close", 1e-9), ("h4_ema50", 1e-6)):
                    got = tail[col].to_numpy(float)
                    want = np.array([r[col] for r in rows], dtype=float)
                    self.assertTrue(np.allclose(got, want, rtol=tol, atol=1e-8),
                                    f"{inst} {col} mismatch max={np.max(np.abs(got - want))}")
                # 신호 정의 자체 확인
                for r in rows:
                    sig = r["signal"]
                    if sig == 1:
                        self.assertGreater(r["h4_close"], r["h4_ema50"])
                        self.assertGreater(r["close"], r["bb_upper"])
                    elif sig == -1:
                        self.assertLess(r["h4_close"], r["h4_ema50"])
                        self.assertLess(r["close"], r["bb_lower"])
                    else:
                        self.assertFalse(r["h4_close"] > r["h4_ema50"] and r["close"] > r["bb_upper"])
                        self.assertFalse(r["h4_close"] < r["h4_ema50"] and r["close"] < r["bb_lower"])
                # 실제 신호가 양쪽 다 들어 있는지(테스트가 공허하지 않도록)
                self.assertTrue(any(r["signal"] != 0 for r in rows))

    def test_synthetic_long_short_and_filter_block(self):
        n1 = 60
        dates1 = pd.date_range("2026-01-01", periods=n1, freq="1h", tz="UTC")
        # 4h: 우상향(종가 > EMA50)
        closes4_up = np.linspace(100.0, 130.0, 40)
        dates4 = pd.date_range("2026-01-01", periods=40, freq="4h", tz="UTC")
        df4_up = pd.DataFrame({"datetime": dates4, "open": closes4_up, "high": closes4_up,
                               "low": closes4_up, "close": closes4_up})
        # 1h: 평탄(100) → 마지막 봉만 급등해 BB 상단 돌파
        c1 = np.full(n1, 100.0)
        c1[-1] = 105.0
        df1 = pd.DataFrame({"datetime": dates1, "open": c1, "high": c1, "low": c1, "close": c1})
        out = gd.build_gd_signals(df1, df4_up)
        self.assertEqual(int(out["signal"].iloc[-1]), 1)

        # 4h 하락(종가 < EMA50)일 때 같은 1h 급등은 롱 신호가 아니다
        closes4_dn = np.linspace(130.0, 100.0, 40)
        df4_dn = pd.DataFrame({"datetime": dates4, "open": closes4_dn, "high": closes4_dn,
                               "low": closes4_dn, "close": closes4_dn})
        out2 = gd.build_gd_signals(df1, df4_dn)
        self.assertEqual(int(out2["signal"].iloc[-1]), 0)

        # 4h 하락 + 1h 급락 → 숏 신호
        c1s = np.full(n1, 100.0)
        c1s[-1] = 95.0
        df1s = pd.DataFrame({"datetime": dates1, "open": c1s, "high": c1s, "low": c1s, "close": c1s})
        out3 = gd.build_gd_signals(df1s, df4_dn)
        self.assertEqual(int(out3["signal"].iloc[-1]), -1)


# ──────────────────────────────────────────────────────────────────────────
# 3) TP +10% / SL -5% 트리거 계산
# ──────────────────────────────────────────────────────────────────────────

class TestTPSL(unittest.TestCase):

    def test_tp_sl_prices_long_short(self):
        tp, sl = gd.tp_sl_prices(1, 100.0)
        self.assertAlmostEqual(tp, 110.0, places=9)
        self.assertAlmostEqual(sl, 95.0, places=9)
        tp, sl = gd.tp_sl_prices(-1, 100.0)
        self.assertAlmostEqual(tp, 90.0, places=9)
        self.assertAlmostEqual(sl, 105.0, places=9)
        tp, sl = gd.tp_sl_prices(1, 46375.10)
        self.assertAlmostEqual(tp, 51012.61, places=6)
        self.assertAlmostEqual(sl, 44056.345, places=6)
        tp, sl = gd.tp_sl_prices(-1, 1489.11)
        self.assertAlmostEqual(tp, 1340.199, places=6)
        self.assertAlmostEqual(sl, 1563.5655, places=6)
        with self.assertRaises(ValueError):
            gd.tp_sl_prices(0, 100.0)

    def test_bar_exit_long_rules(self):
        tp, sl = 110.0, 95.0
        # 아무것도 안 닿음
        self.assertEqual(gd.check_bar_exit(1, 100, 105, 97, tp, sl), (None, None))
        # TP 터치
        self.assertEqual(gd.check_bar_exit(1, 100, 110.5, 99, tp, sl), ("TP", 110.0))
        # SL 터치
        self.assertEqual(gd.check_bar_exit(1, 100, 101, 94.9, tp, sl), ("SL", 95.0))
        # 같은 봉에서 둘 다 닿으면 SL 먼저(보수적, 백테스트 simulate_fixed 와 동일)
        self.assertEqual(gd.check_bar_exit(1, 100, 115, 94, tp, sl), ("SL", 95.0))
        # 시가 갭: SL 아래 시가 → 시가 체결
        self.assertEqual(gd.check_bar_exit(1, 93, 96, 92, tp, sl), ("SL_gap", 93))
        # 시가 갭: TP 위 시가 → 시가 체결
        self.assertEqual(gd.check_bar_exit(1, 112, 113, 111, tp, sl), ("TP_gap", 112))

    def test_bar_exit_short_rules(self):
        tp, sl = 90.0, 105.0
        self.assertEqual(gd.check_bar_exit(-1, 100, 104, 91, tp, sl), (None, None))
        self.assertEqual(gd.check_bar_exit(-1, 100, 101, 89.5, tp, sl), ("TP", 90.0))
        self.assertEqual(gd.check_bar_exit(-1, 100, 105.5, 99, tp, sl), ("SL", 105.0))
        # 둘 다 닿으면 SL 먼저
        self.assertEqual(gd.check_bar_exit(-1, 100, 106, 89, tp, sl), ("SL", 105.0))
        self.assertEqual(gd.check_bar_exit(-1, 106, 107, 105, tp, sl), ("SL_gap", 106))
        self.assertEqual(gd.check_bar_exit(-1, 89, 90, 88, tp, sl), ("TP_gap", 89))

    def test_gross_return_pct(self):
        self.assertAlmostEqual(gd.gross_return_pct(1, 100.0, 110.0), 10.0)
        self.assertAlmostEqual(gd.gross_return_pct(1, 100.0, 95.0), -5.0)
        self.assertAlmostEqual(gd.gross_return_pct(-1, 100.0, 90.0), 10.0)
        self.assertAlmostEqual(gd.gross_return_pct(-1, 100.0, 105.0), -5.0)

    def test_tp_sl_strings_rounded_to_tick(self):
        tp, sl, tpf, slf = bot.tp_sl_strings(1, 46375.10, "0.01")
        self.assertEqual(tp, "51012.61")
        self.assertEqual(sl, sizing.fmt_px(sizing.round_to_tick(44056.345, "0.01", "up"), "0.01"))
        self.assertLessEqual(tpf, 51012.61 + 1e-9)
        self.assertGreaterEqual(slf, 44056.345 - 1e-9)
        # 숏: TP 는 위(쉽게), SL 은 아래(타이트하게) 반올림
        tp, sl, tpf, slf = bot.tp_sl_strings(-1, 46375.10, "0.01")
        self.assertEqual(tp, "41737.59")
        self.assertEqual(sl, sizing.fmt_px(sizing.round_to_tick(48693.855, "0.01", "down"), "0.01"))

    def test_entry_order_attaches_tpsl(self):
        body = bot.build_entry_order("BTC-USDT-SWAP", 1, "1.07", "net_mode",
                                     "51012.61", "44056.35", "gdebtc1", "gdtbtc1")
        self.assertEqual(body["side"], "buy")
        self.assertEqual(body["ordType"], "market")
        self.assertEqual(body["tdMode"], "cross")
        self.assertEqual(body["posSide"], "net")
        a = body["attachAlgoOrds"][0]
        self.assertEqual(a["tpTriggerPx"], "51012.61")
        self.assertEqual(a["tpOrdPx"], "-1")
        self.assertEqual(a["slTriggerPx"], "44056.35")
        self.assertEqual(a["slOrdPx"], "-1")
        self.assertEqual(a["tpTriggerPxType"], "last")
        self.assertEqual(a["slTriggerPxType"], "last")

        body_s = bot.build_entry_order("ETH-USDT-SWAP", -1, "3.35", "long_short_mode",
                                       "1340.19", "1563.56", "gdeeth1", "gdteth1")
        self.assertEqual(body_s["side"], "sell")
        self.assertEqual(body_s["posSide"], "short")


# ──────────────────────────────────────────────────────────────────────────
# 4) ctVal / lotSz / minSz 수량 계산
# ──────────────────────────────────────────────────────────────────────────

class TestPositionSizing(unittest.TestCase):

    def test_btc_eth_with_live_specs(self):
        specs = load_specs()["demo"]
        btc, eth = specs["BTC-USDT-SWAP"], specs["ETH-USDT-SWAP"]
        q = sizing.calc_contracts(500, 46375.10, btc["ctVal"], btc["lotSz"], btc["minSz"],
                                  leverage=1, max_mkt_sz=btc["maxMktSz"])
        self.assertEqual(q, Decimal("1.07"))
        self.assertLessEqual(sizing.notional_usd(q, 46375.10, btc["ctVal"]), 500.0)
        # 한 스텝(lotSz)만 더 올려도 예산 초과 → 초과 금지 확인
        self.assertGreater(sizing.notional_usd(q + Decimal("0.01"), 46375.10, btc["ctVal"]), 500.0)
        self.assertEqual(sizing.fmt_qty(q), "1.07")

        q2 = sizing.calc_contracts(500, 1489.11, eth["ctVal"], eth["lotSz"], eth["minSz"],
                                   leverage=1, max_mkt_sz=eth["maxMktSz"])
        self.assertEqual(q2, Decimal("3.35"))
        self.assertLessEqual(sizing.notional_usd(q2, 1489.11, eth["ctVal"]), 500.0)
        self.assertGreater(sizing.notional_usd(q2 + Decimal("0.01"), 1489.11, eth["ctVal"]), 500.0)
        self.assertEqual(sizing.fmt_qty(q2), "3.35")

    def test_min_size_returns_zero(self):
        q = sizing.calc_contracts(1.0, 46375.10, "0.01", "0.01", "0.01", leverage=1)
        self.assertEqual(q, Decimal("0"))
        q = sizing.calc_contracts(500, 100.0, "1", "1", "6", leverage=1)
        self.assertEqual(q, Decimal("0"))  # 5계약 < minSz 6

    def test_rounding_with_integer_lot_and_max_mkt(self):
        q = sizing.calc_contracts(1000, 100, "1", "1", "1", leverage=1)
        self.assertEqual(q, Decimal("10"))
        self.assertEqual(sizing.fmt_qty(q), "10")
        q = sizing.calc_contracts(1_000_000, 100, "1", "1", "1", leverage=1, max_mkt_sz="5")
        self.assertEqual(q, Decimal("5"))

    def test_leverage_must_be_one(self):
        with self.assertRaises(ValueError):
            sizing.calc_contracts(500, 46375.10, "0.01", "0.01", "0.01", leverage=5)

    def test_never_exceeds_budget_property(self):
        specs = load_specs()["demo"]
        for inst, s in specs.items():
            for budget in (50, 100, 250, 500, 999.99, 5000):
                for price in (1.0, 7.77, 100.0, 1489.11, 46375.10, 99999.9):
                    q = sizing.calc_contracts(budget, price, s["ctVal"], s["lotSz"], s["minSz"], leverage=1)
                    if q == 0:
                        continue
                    # lotSz 배수인지
                    self.assertEqual((q / Decimal(s["lotSz"])) % 1, 0)
                    self.assertGreaterEqual(q, Decimal(s["minSz"]))
                    self.assertLessEqual(sizing.notional_usd(q, price, s["ctVal"]), budget + 1e-6)

    def test_tick_rounding_helpers(self):
        self.assertEqual(sizing.round_to_tick(51012.61, "0.01", "down"), Decimal("51012.61"))
        self.assertEqual(sizing.round_to_tick(44056.345, "0.01", "up"), Decimal("44056.35"))
        self.assertEqual(sizing.round_to_tick(95.005, "0.01", "up"), Decimal("95.01"))
        self.assertEqual(sizing.fmt_px(Decimal("51012.6"), "0.01"), "51012.60")
        self.assertEqual(sizing.fmt_qty(Decimal("1.070")), "1.07")
        self.assertEqual(sizing.fmt_qty(Decimal("10.00")), "10")

    def test_parse_exchange_position(self):
        rows_net = [{"instId": "BTC-USDT-SWAP", "pos": "0.55", "posSide": "net", "avgPx": "46375.1", "cTime": "1798036800000"}]
        p = bot.parse_exchange_position(rows_net, "BTC-USDT-SWAP")
        self.assertEqual((p["dir"], p["sz"]), (1, 0.55))
        rows_short = [{"instId": "BTC-USDT-SWAP", "pos": "-1.2", "posSide": "net", "avgPx": "47000", "cTime": "1"}]
        p = bot.parse_exchange_position(rows_short, "BTC-USDT-SWAP")
        self.assertEqual((p["dir"], p["sz"]), (-1, 1.2))
        rows_hs = [{"instId": "ETH-USDT-SWAP", "pos": "3.35", "posSide": "short", "avgPx": "1500", "cTime": "1"}]
        p = bot.parse_exchange_position(rows_hs, "ETH-USDT-SWAP")
        self.assertEqual((p["dir"], p["sz"]), (-1, 3.35))
        rows_flat = [{"instId": "BTC-USDT-SWAP", "pos": "0", "posSide": "net"}]
        self.assertIsNone(bot.parse_exchange_position(rows_flat, "BTC-USDT-SWAP"))

    def test_cl_ord_id_format(self):
        cid = bot.make_cl_ord_id("BTC-USDT-SWAP", "e", 1798036920000)
        self.assertLessEqual(len(cid), 32)
        self.assertTrue(cid.isalnum())


# ──────────────────────────────────────────────────────────────────────────
# 5) paper_trade 흐름 (가짜 DemoClient·공개 시세로 오프라인 검증)
# ──────────────────────────────────────────────────────────────────────────

class SignalEndPublic(FakePublic):
    """fixture 를 마지막 신호봉에서 끝나도록 잘라 주는 공개 시세 (진입 신호 테스트용)."""

    def __init__(self, inst):
        super().__init__()
        df1 = load_fixture_prices(inst, "1H")
        df4 = load_fixture_prices(inst, "4H")
        out = gd.build_gd_signals(df1, df4)
        nz = out.index[out["signal"] != 0]
        self.inst = inst
        self.cutoff_ts = int(out.loc[nz[-1], "ts"])
        self.signal = int(out.loc[nz[-1], "signal"])
        self.df1 = df1[df1["ts"] <= self.cutoff_ts].copy()
        self.df4 = df4.copy()

    def get_candles(self, inst_id, bar, limit=300):
        df = self.df1 if bar.upper().startswith("1") else self.df4
        rows = []
        for r in df.sort_values("ts", ascending=False).itertuples(index=False):
            rows.append([str(int(r.ts)), str(r.open), str(r.high), str(r.low), str(r.close), "0", "0", "0", "1"])
        # 진행 중 봉(confirm=0): 신호봉 다음 1h 봉이 아직 진행 중인 상황
        rows.insert(0, [str(self.cutoff_ts + 3_600_000), "1", "999999", "0.0001", "1", "0", "0", "0", "0"])
        return rows


class FakeDemo:
    """네트워크 없이 DemoClient 흐름을 흉내 낸다."""

    def __init__(self):
        self.positions = []
        self.algo_pending = {}
        self.algo_history = {}
        self.orders = []
        self.orders_history = {}
        self.calls = []
        self.fill_px = "46375.10"

    def safe(self, t):
        return str(t)

    def get_account_config(self):
        return {"posMode": "net_mode", "acctLv": "2"}

    def set_leverage(self, inst, lever="1", mgn_mode="cross"):
        self.calls.append(("set_leverage", inst, lever))
        return []

    def get_positions(self, inst=None):
        return [p for p in self.positions if (inst is None or p["instId"] == inst)]

    def place_order(self, body):
        self.calls.append(("place_order", body))
        oid = f"ord{len(self.orders) + 1}"
        sz = Decimal(str(body["sz"]))
        signed = sz if body["side"] == "buy" else -sz
        self.positions.append({
            "instId": body["instId"], "pos": str(signed), "posSide": body.get("posSide", "net"),
            "avgPx": self.fill_px, "cTime": "1798036920000",
        })
        self.orders.append({
            "ordId": oid, "state": "filled", "accFillSz": body["sz"], "avgPx": self.fill_px,
            "uTime": "1798036920000", "ts": "1798036920000", "side": body["side"], "instId": body["instId"],
        })
        self.algo_pending.setdefault(body["instId"], []).append({"algoId": "algo1", "state": "live", "ordType": "oco"})
        return [{"ordId": oid, "sCode": "0", "sMsg": ""}]

    def get_order(self, inst, ord_id):
        return next(o for o in self.orders if o["ordId"] == ord_id)

    def get_orders_history(self, inst, limit=50):
        return list(self.orders_history.get(inst, []))

    def get_algo_pending(self, inst, ord_type="oco"):
        return list(self.algo_pending.get(inst, []))

    def get_algo_history(self, inst, ord_type="oco", state="effective"):
        return list(self.algo_history.get(inst, []))


class TestPaperTradeFlow(unittest.TestCase):

    def setUp(self):
        self.inst = "ETH-USDT-SWAP"
        self.pub = SignalEndPublic(self.inst)
        self.assertEqual(self.pub.signal, -1)  # fixture 마지막 신호봉은 숏 신호
        self.cfg = base_cfg()
        self.now = datetime.fromtimestamp((self.pub.cutoff_ts + 3_600_000 + 120_000) / 1000, tz=timezone.utc)
        self.state = {"positions": {}, "trades": [], "last_signal_bar": {}}

    def test_entry_then_hold_then_tp_close_then_no_reentry(self):
        demo = FakeDemo()
        demo.fill_px = "1489.11"
        # 1) 신호봉 직후(마감 2분 뒤) → 숏 진입 주문 + TP/SL 부착
        row, notes = bot.process_instrument_paper(demo, self.pub, self.cfg, self.inst,
                                                 self.state, "net_mode", self.now)
        self.assertIn("진입 체결", row["action"])
        orders = [c for c in demo.calls if c[0] == "place_order"]
        self.assertEqual(len(orders), 1)
        body = orders[0][1]
        self.assertEqual(body["side"], "sell")
        self.assertEqual(body["sz"], "3.35")
        self.assertEqual(len(body["attachAlgoOrds"]), 1)
        self.assertEqual(body["attachAlgoOrds"][0]["tpOrdPx"], "-1")
        self.assertEqual(body["attachAlgoOrds"][0]["slOrdPx"], "-1")
        # TP = 진입가 -10% (tick 0.01 반올림), SL = 진입가 +5%
        self.assertEqual(body["attachAlgoOrds"][0]["tpTriggerPx"], "1340.20")
        self.assertEqual(body["attachAlgoOrds"][0]["slTriggerPx"], "1563.56")
        sp = self.state["positions"][self.inst]
        self.assertEqual(sp["dir"], -1)
        self.assertEqual(sp["sz"], "3.35")
        # 레버리지 1배 강제 호출 확인
        self.assertIn(("set_leverage", self.inst, "1"), demo.calls)

        # 2) 같은 시각에 다시 실행 → 보유 중이라 신호 무시(중복 주문 없음)
        row2, _ = bot.process_instrument_paper(demo, self.pub, self.cfg, self.inst,
                                               self.state, "net_mode", self.now)
        self.assertIn("보유 중", row2["action"])
        self.assertEqual(len([c for c in demo.calls if c[0] == "place_order"]), 1)

        # 3) TP 청산 시뮬레이션: 거래소 포지션 0, OCO 이력 effective(actualSide=tp)
        demo.positions = []
        demo.algo_pending = {}
        entry_ts = int(self.state["positions"][self.inst]["entry_ts_ms"])
        demo.algo_history[self.inst] = [{
            "state": "effective", "actualSide": "tp", "actualPx": "1340.19",
            "triggerTime": str(entry_ts + 3_600_000),
        }]
        demo.orders_history[self.inst] = [{
            "state": "filled", "side": "buy", "avgPx": "1340.15", "ts": str(entry_ts + 3_600_000),
            "uTime": str(entry_ts + 3_600_000),
        }]
        row3, notes3 = bot.process_instrument_paper(demo, self.pub, self.cfg, self.inst,
                                                    self.state, "net_mode", self.now)
        self.assertNotIn(self.inst, self.state["positions"])
        self.assertEqual(len(self.state["trades"]), 1)
        tr = self.state["trades"][0]
        self.assertEqual(tr["exit_reason"], "TP")
        self.assertEqual(tr["exit_px"], 1340.15)
        self.assertAlmostEqual(tr["gross_return_pct"], (1 - 1340.15 / 1489.11) * 100, places=2)
        self.assertTrue(any("청산 확인" in n for n in notes3))
        # 같은 신호봉은 이미 처리했으므로 재진입하지 않는다
        self.assertIn("이미 처리한 신호봉", row3["action"])
        self.assertEqual(len([c for c in demo.calls if c[0] == "place_order"]), 1)

    def test_stale_signal_is_skipped(self):
        demo = FakeDemo()
        # 마감 2시간 뒤에 실행 → 신호 시효 지남
        later = datetime.fromtimestamp((self.pub.cutoff_ts + 3_600_000 + 2 * 3_600_000) / 1000, tz=timezone.utc)
        row, _ = bot.process_instrument_paper(demo, self.pub, self.cfg, self.inst,
                                              self.state, "net_mode", later)
        self.assertIn("신호 시효 지남", row["action"])
        self.assertEqual([c for c in demo.calls if c[0] == "place_order"], [])

    def test_position_adopted_and_missing_protection_warned(self):
        demo = FakeDemo()
        demo.positions = [{"instId": self.inst, "pos": "-3.35", "posSide": "net",
                          "avgPx": "1489.11", "cTime": "1798036000000"}]
        demo.algo_pending = {}  # 보호주문 조회 안 됨 → 경고만, 주문 없음
        row, notes = bot.process_instrument_paper(demo, self.pub, self.cfg, self.inst,
                                                  self.state, "net_mode", self.now)
        self.assertIn(self.inst, self.state["positions"])
        self.assertEqual(self.state["positions"][self.inst]["dir"], -1)
        self.assertTrue(any("알고주문이 조회되지 않았" in n for n in notes))
        self.assertEqual([c for c in demo.calls if c[0] in ("place_order",)], [])


if __name__ == "__main__":
    unittest.main()
