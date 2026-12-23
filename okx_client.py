#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OKX Demo Trading 전용 REST 클라이언트.

안전장치 (하드코딩):
  * 실전(Production) 거래 전환 플래그가 없다 — 모든 인증 요청은 Demo Trading 이다.
  * 인증 요청 헤더에 `x-simulated-trading: 1` 이 **반드시** 포함되어야 하며,
    빠졌거나 값이 다르면 요청을 보내지 않고 SafetyError 로 중단한다.
  * 베이스 URL 은 상수(OKX_REST_BASE)로 고정. 환경변수(OKX_BASE_URL 등)나 OKX_LIVE 류
    플래그가 있으면 즉시 거부한다.
  * API 키/시크릿/패스프레이즈 값은 출력·로그에 쓰지 않는다(redact).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import datetime, timezone
from urllib.parse import urlencode, urlparse

import requests

# ── 고정 상수 (변경 금지) ────────────────────────────────────────────────
OKX_REST_BASE = "https://openapi.okx.com"
ALLOWED_HOSTS = ("openapi.okx.com", "www.okx.com")
SIMULATED_HEADER = "x-simulated-trading"
SIMULATED_VALUE = "1"

# 이런 환경변수가 있으면 실전 전환 시도로 보고 거부한다.
FORBIDDEN_ENV_VARS = ("OKX_BASE_URL", "OKX_REST_BASE", "OKX_LIVE", "OKX_LIVE_TRADING", "OKX_PRODUCTION")


class SafetyError(RuntimeError):
    pass


class OKXAPIError(RuntimeError):
    pass


def now_iso_ms() -> str:
    """OK-ACCESS-TIMESTAMP: ISO 8601 UTC, 밀리초 3자리 (예: 2026-12-23T14:00:00.123Z)."""
    dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def assert_demo_headers(headers: dict) -> None:
    """헤더에 x-simulated-trading: 1 이 정확히 있는지 강제 확인."""
    lowered = {str(k).lower(): v for k, v in headers.items()}
    if str(lowered.get(SIMULATED_HEADER, "")) != SIMULATED_VALUE:
        raise SafetyError(
            f"OKX Demo 전용: 인증 요청 헤더에 '{SIMULATED_HEADER}: {SIMULATED_VALUE}' 가 필수입니다. 요청을 거부합니다."
        )


def enforce_base_url(base_url: str) -> None:
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise SafetyError(f"허용되지 않은 OKX 베이스 URL 입니다: {base_url!r}")


def assert_no_live_env(env: dict | None = None) -> None:
    """실전 전환을 시도하는 환경변수가 있으면 거부한다."""
    env = os.environ if env is None else env
    for name in FORBIDDEN_ENV_VARS:
        if str(env.get(name, "")).strip():
            raise SafetyError(
                f"환경변수 {name} 이(가) 설정되어 있어 실행을 거부합니다. 이 봇은 OKX Demo Trading 전용입니다."
            )
    sim = env.get("OKX_SIMULATED_TRADING")
    if sim is not None and str(sim).strip() not in ("", "1"):
        raise SafetyError("OKX_SIMULATED_TRADING 은 '1' 외의 값으로 설정할 수 없습니다.")


def sign_request(secret_key: str, timestamp: str, method: str, request_path: str, body_str: str = "") -> str:
    """OKX REST 서명: base64( HMAC-SHA256(secret, timestamp + method + requestPath + body) )."""
    prehash = (timestamp + method.upper() + request_path + (body_str or "")).encode("utf-8")
    digest = hmac.new(secret_key.encode("utf-8"), prehash, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def _parse_response(resp, label: str) -> list:
    try:
        payload = resp.json()
    except ValueError as e:  # noqa: F841
        raise OKXAPIError(f"OKX 응답이 JSON 이 아닙니다 ({label}): HTTP {getattr(resp, 'status_code', '?')}") from None
    code = str(payload.get("code", ""))
    if code != "0":
        data = payload.get("data")
        detail = ""
        if isinstance(data, list) and data:
            parts = [f"sCode={d.get('sCode')} sMsg={d.get('sMsg')}"
                     for d in data if isinstance(d, dict)]
            if parts:
                detail = " | " + "; ".join(parts)
        raise OKXAPIError(f"OKX 오류 ({label}): code={code} msg={payload.get('msg', '')}{detail}")
    data = payload.get("data")
    return data if isinstance(data, list) else []


def _redact(text, *secrets) -> str:
    out = str(text)
    for s in secrets:
        if s and len(str(s)) >= 4:
            out = out.replace(str(s), "****")
    return out


class PublicClient:
    """공개 시세·상품규격 조회 (인증 없음). dry_run 은 이 클라이언트만 사용한다."""

    def __init__(self, base_url: str = OKX_REST_BASE):
        enforce_base_url(base_url)
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()

    def _get(self, path: str, params: dict | None = None, demo: bool = False) -> list:
        query = ("?" + urlencode(params)) if params else ""
        headers = {"Accept": "application/json", "User-Agent": "okx-demo-swing-bot"}
        if demo:
            # Demo 계좌의 상품규격(tickSz 등)을 조회할 때만 사용 (공개 데이터, 인증 없음)
            headers[SIMULATED_HEADER] = SIMULATED_VALUE
        resp = self.session.get(self.base_url + path + query, headers=headers, timeout=20)
        return _parse_response(resp, path)

    def get_time(self) -> dict:
        return self._get("/api/v5/public/time")[0]

    def get_ticker(self, inst_id: str) -> dict:
        return self._get("/api/v5/market/ticker", {"instId": inst_id})[0]

    def get_candles(self, inst_id: str, bar: str, limit: int = 300) -> list:
        return self._get("/api/v5/market/candles", {"instId": inst_id, "bar": bar, "limit": limit})

    def get_instruments(self, inst_id: str, demo: bool = False) -> dict:
        return self._get("/api/v5/public/instruments", {"instType": "SWAP", "instId": inst_id}, demo=demo)[0]


class DemoClient:
    """OKX Demo Trading 인증 클라이언트 (x-simulated-trading: 1 강제)."""

    def __init__(self, api_key: str, secret_key: str, passphrase: str, base_url: str = OKX_REST_BASE):
        enforce_base_url(base_url)
        assert_no_live_env()
        missing = [n for n, v in (
            ("OKX_DEMO_API_KEY", api_key),
            ("OKX_DEMO_SECRET_KEY", secret_key),
            ("OKX_DEMO_PASSPHRASE", passphrase),
        ) if not v]
        if missing:
            raise SafetyError("시크릿 누락: " + ", ".join(missing))
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._secret = secret_key
        self._pass = passphrase
        self.session = requests.Session()
        # 테스트에서 가로채기 쉽도록 전송 함수를 속성으로 둔다.
        self._send = self.session.request

    def safe(self, text) -> str:
        return _redact(text, self._key, self._secret, self._pass)

    def _build_headers(self, method: str, request_path: str, body_str: str, ts: str | None = None) -> dict:
        timestamp = ts or now_iso_ms()
        headers = {
            "OK-ACCESS-KEY": self._key,
            "OK-ACCESS-SIGN": sign_request(self._secret, timestamp, method, request_path, body_str),
            "OK-ACCESS-TIMESTAMP": timestamp,
            "OK-ACCESS-PASSPHRASE": self._pass,
            "Content-Type": "application/json",
            "Accept": "application/json",
            # ★ Demo Trading 강제 헤더 — 이 줄은 지우거나 바꿀 수 없다.
            SIMULATED_HEADER: SIMULATED_VALUE,
        }
        return headers

    def request(self, method: str, path: str, params: dict | None = None, body=None) -> list:
        method = method.upper()
        query = ("?" + urlencode(params)) if params else ""
        request_path = path + query
        body_str = "" if body is None else json.dumps(body, separators=(",", ":"))
        headers = self._build_headers(method, request_path, body_str)
        # ★ 매 요청 직전 강제 확인: 헤더가 없거나 값이 다르면 네트워크로 나가지 않는다.
        assert_demo_headers(headers)
        resp = self._send(method, self.base_url + request_path, headers=headers,
                          data=(body_str or None), timeout=20)
        return _parse_response(resp, path)

    # ── 계좌 ──────────────────────────────────────────────────────────
    def get_account_config(self) -> dict:
        return self.request("GET", "/api/v5/account/config")[0]

    def get_balance(self) -> list:
        return self.request("GET", "/api/v5/account/balance")

    def get_positions(self, inst_id: str | None = None) -> list:
        params = {"instType": "SWAP"}
        if inst_id:
            params["instId"] = inst_id
        return self.request("GET", "/api/v5/account/positions", params)

    def set_leverage(self, inst_id: str, lever: str = "1", mgn_mode: str = "cross") -> list:
        if str(lever) != "1":
            raise SafetyError("이 봇은 1배 레버리지 고정입니다.")
        return self.request("POST", "/api/v5/account/set-leverage",
                            body={"instId": inst_id, "lever": "1", "mgnMode": mgn_mode})

    # ── 주문 ──────────────────────────────────────────────────────────
    def place_order(self, body: dict) -> list:
        return self.request("POST", "/api/v5/trade/order", body=body)

    def place_algo_order(self, body: dict) -> list:
        return self.request("POST", "/api/v5/trade/order-algo", body=body)

    def cancel_algo_orders(self, algo_orders: list[dict]) -> list:
        """대기 중인 알고주문 취소 (POST /api/v5/trade/cancel-algos, 본문은 배열)."""
        return self.request("POST", "/api/v5/trade/cancel-algos", body=algo_orders)

    def get_order(self, inst_id: str, ord_id: str) -> dict:
        return self.request("GET", "/api/v5/trade/order", {"instId": inst_id, "ordId": ord_id})[0]

    def get_orders_history(self, inst_id: str, limit: int = 50) -> list:
        return self.request("GET", "/api/v5/trade/orders-history",
                            {"instType": "SWAP", "instId": inst_id, "limit": limit})

    def get_algo_pending(self, inst_id: str, ord_type: str = "oco") -> list:
        return self.request("GET", "/api/v5/trade/orders-algo-pending",
                            {"ordType": ord_type, "instType": "SWAP", "instId": inst_id})

    def get_algo_history(self, inst_id: str, ord_type: str = "oco", state: str = "effective") -> list:
        return self.request("GET", "/api/v5/trade/orders-algo-history",
                            {"ordType": ord_type, "state": state, "instType": "SWAP",
                             "instId": inst_id, "limit": 50})
