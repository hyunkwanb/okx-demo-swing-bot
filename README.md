# OKX Demo Swing Bot (`okx-demo-swing-bot`)

OKX **Demo Trading(모의투자)** 계좌로 `G-D 1h` 전략 신호를 계산하고, 원할 때 모의주문까지 넣어 보는 GitHub Actions 봇입니다.

> ⚠️ **OKX Demo Trading 전용입니다.** 실전 계좌·실제 돈과 무관하며, 어떤 결과도 투자 조언이 아닙니다.
> 실전 거래 전환 플래그는 코드에 없습니다.

## 전략 — G-D 1h (고정 TP +10% / SL -5%)

기존 백테스트(`projects/okx-futures-backtest`: `backtest_okx_round2.py` · `backtest_okx_round3.py` · `backtest_okx_exit.py` `tp10_sl5`)와
진입·청산 규칙이 **동일**합니다.

| 구분 | 규칙 |
|---|---|
| 대상 | `ETH-USDT-SWAP` 단독 (USDT 무기한 스왑, 1포지션) — 365일 백테스트 ETH +208.52% vs BTC +110.19%, 최소 계약 크기($500 예산에 ETH 0.1계약≈$152로 진입 가능) 기준 |
| 4h 필터 | 1h 봉 종가 시점에 이미 마감된 최근 4h 봉의 `close > 4h EMA50` → 롱 허용 / `< EMA50` → 숏 허용 |
| 1h 진입 | 롱 허용 + 1h 종가 > 볼린저밴드(20, 2σ, ddof=0) **상단** → 롱(+1)<br>숏 허용 + 1h 종가 < 볼린저밴드 **하단** → 숏(-1) |
| 체결 시점 | 신호봉(t) 1h 종가 확정 → 다음 1h 봉(t+1) 시가. 봇은 매시 정각+2분(KST 매시 2분)에 시장가 진입 |
| 청산 | 진입 주문에 **TP +10% / SL -5%** OCO 부착(`attachAlgoOrds`, 트리거 `last`, 주문가 시장가 `-1`). 보유 중 신호는 무시 |
| 레버리지 | **1배 고정** (`cross`) |
| 방향 | 양방향 (롱·숏) |
| 예산 상한 | 총 **$500** = `ETH-USDT-SWAP` 종목당 **$500** (`config.json` `budget`, 향후 실전도 $500 기준) |
| 수량 계산 | 공개 `instruments` API의 `ctVal`·`lotSz`·`minSz`·`maxMktSz` 로 **내림** 계산 (예산 초과 금지). Demo 계좌는 `tickSz` 가 다를 수 있어 `x-simulated-trading: 1` 로 조회 |
| 수수료·펀딩비 | 봇은 기록하지 않음 (백테스트의 0.14% 왕복·펀딩비 미반영 가정과 같음) |

- `config.json` 의 전략 파라미터(EMA50·BB20 2σ·TP 10%·SL 5%·1배)는 코드 상수와 **정확히 일치해야만** 실행됩니다. 다르면 `SafetyError` 로 중단합니다.
- 신호 로직은 백테스트 원본(`build_gd`)과 365일 데이터 **9,239봉 전수 비교 결과 신호 불일치 0** 입니다(`tests/fixtures/expected_signals.json` 로 200봉 단위 회귀 테스트).

## 실행 모드

| 모드 | 하는 일 | 주문 | 인증 |
|---|---|---|---|
| `dry_run` (기본) | 공개 시세로 현재 신호·가상 주문(규격·TP/SL)만 출력 (`GITHUB_STEP_SUMMARY`) | ❌ 없음 | ❌ 없음 |
| `paper_trade` | OKX Demo Trading 모의계좌에 진입 시장가 + TP/SL 부착 주문, 청산 확인, 상태 기록 | ⭕ **Demo 계좌만** | ⭕ Demo API 키 |

### 스케줄

| 실행 | 시각 | 모드 |
|---|---|---|
| `schedule` cron `2 * * * *` | 매시 02분 UTC (= 매시 02분 KST) | 시크릿 3개(`OKX_DEMO_API_KEY`·`OKX_DEMO_SECRET_KEY`·`OKX_DEMO_PASSPHRASE`)가 **모두** 있으면 `paper_trade`, 없으면 `dry_run` |
| `workflow_dispatch` | 수동 | 입력 `mode` (기본 `dry_run`) · `inst` (기본 `all`) |

## 안전장치 (코드에 강제)

1. **`x-simulated-trading: 1` 헤더 필수**: OKX 인증 요청은 모두 `okx_client.DemoClient` 를 거칩니다.
   요청을 보내기 직전 `assert_demo_headers()` 가 헤더에 `x-simulated-trading: 1` 이 정확히 있는지 확인하고,
   빠졌거나 값이 다르면 네트워크로 보내지 않고 `SafetyError` 로 중단합니다. 환경변수로 끌 수 없습니다.
2. **실전 전환 플래그 없음**: `OKX_LIVE`·`OKX_LIVE_TRADING`·`OKX_PRODUCTION`·`OKX_BASE_URL`·`OKX_REST_BASE`·`OKX_SIMULATED_TRADING≠1`
   환경변수가 하나라도 있으면 즉시 거부합니다. 베이스 URL 은 `https://openapi.okx.com` 상수 고정(https + 허용 호스트만).
3. **기본이 `dry_run`**: `dry_run` 은 `PublicClient`(인증 없음)만 만들어지며, `DemoClient` 가 생성되면 테스트에서 실패합니다.
4. **1배 레버리지 강제**: `paper_trade` 시작 시 종목별 `set-leverage lever=1` 호출, `config` 레버리지가 1이 아니면 거부.
5. **수량 내림(초과 금지)**: `Decimal` 로 계산. `lotSz` 배수로 내림, `minSz` 미만이면 주문하지 않음, `maxMktSz` 상한 적용.
6. **시크릿 비노출**: API Key/Secret/Passphrase 값은 출력·요약·파일에 쓰지 않고 `****` 로 마스킹합니다.
7. **상태 일관성**: `state/state.json`(추적 포지션·거래·마지막 처리 신호봉)을 `paper_trade` 후 커밋.
   - 진입은 신호봉당 1회(같은 신호봉 재처리 방지), 신호봉 마감 후 20분이 지났으면 건너뜀(cron 정각+2분 기준, Actions 지연 감안).
   - 상태가 비어도 거래소에 데모 포지션이 있으면 채택(평균단가 기준 TP/SL 재계산).
   - 보유 중인데 대기 TP/SL(OCO) 알고주문이 조회되지 않으면 **경고만** 남기고 중복 주문은 넣지 않음.
   - 진입 주문 접수 후 체결 확인이 지연되면 상태에 넣지 않고 다음 실행에서 거래소 포지션으로 동기화.

## 파일 구성

| 파일 | 설명 |
|---|---|
| `bot.py` | CLI 엔트리(`--mode dry_run|paper_trade`, `--inst all|ETH-USDT-SWAP`), dry_run/paper_trade 흐름 |
| `gd_strategy.py` | G-D 1h 신호(4h EMA50 매핑 + 1h BB20 2σ), TP/SL 가격·봉 내 트리거 판정 |
| `sizing.py` | `ctVal`·`lotSz`·`minSz` 수량 계산(내림), tick 반올림 |
| `okx_client.py` | 공개 시세 클라이언트 + Demo Trading 인증 클라이언트(헤더 강제·서명) |
| `config.json` | 전략·예산·종목·안전 설정 |
| `state/state.json` | 데모 추적 상태(워크플로가 커밋) |
| `.github/workflows/okx-demo-bot.yml` | 매시 정각+2분 cron + 수동 실행 워크플로 |
| `tests/` | 오프라인 단위 테스트 + fixture(백테스트 데이터 tail·기대 신호·상품 규격) |

## 로컬 실행 (dry_run — 키 없이 가능)

```bash
pip install -r requirements.txt
python bot.py --mode dry_run --inst all

# 오프라인 단위 테스트 (네트워크 없음)
python3 -m unittest discover -s tests -v
```

## GitHub 저장소 설정 (관리자 1회)

저장소: `hyunkwanb/okx-demo-swing-bot` (public)

1. 저장소 **Settings → Secrets and variables → Actions → Secrets → New repository secret** 에 3개를 등록합니다.

   | 이름 | 값 |
   |---|---|
   | `OKX_DEMO_API_KEY` | OKX **Demo Trading API** Key (실전 API 키 금지) |
   | `OKX_DEMO_SECRET_KEY` | OKX **Demo Trading API** Secret Key |
   | `OKX_DEMO_PASSPHRASE` | Demo Trading API Key 생성 시 정한 Passphrase |

   > Demo API 키 발급 경로: OKX 로그인 → **Trade → Demo Trading → Personal Center → Demo Trading API → Create API Key**.
   > 시크릿 값은 채팅·파일·커밋에 남기지 말고 GitHub 웹 화면 또는 `gh secret set` stdin 으로만 입력하세요.
   > `gh secret set OKX_DEMO_API_KEY -R hyunkwanb/okx-demo-swing-bot` (붙여넣기 후 Ctrl-D)

2. **Actions** 탭 → **OKX Demo Swing Bot** → Run workflow → `mode=dry_run`, `inst=all` 로 먼저 신호 표를 확인합니다.
3. 시크릿 3개가 모두 등록되면 **매시 02분 스케줄이 자동으로 `paper_trade`** 로 실행됩니다. 잠시 멈추려면 시크릿을 지우거나 워크플로를 disable 하세요.
4. 한 번만 수동 모의주문을 내려면 `mode=paper_trade` 로 Run workflow.

## 실행 후 확인

- Actions 실행 페이지의 **Job Summary** 에 신호 표·처리 결과·메모·추적 포지션이 마크다운으로 남습니다.
- `state/state.json` 에 추적 포지션과 최근 거래(최대 200건)가 커밋됩니다(`chore: update OKX demo state [skip ci]`).
- OKX Demo Trading 화면의 포지션·주문 이력과 대조하세요.

## 알려진 차이·한계

- **2분 지연**: cron 이 정각+2분이라 백테스트의 "t+1봉 시가" 보다 약 2분 늦게 시장가로 진입합니다.
- **부착 TP/SL 기준가**: 주문에 부착하는 TP/SL 트리거는 주문 직전 `last` 가격 기준으로 계산됩니다(체결 평균가와 보통 1틱 이내 차이). `state` 의 기록용 TP/SL 은 체결 평균가 기준으로 다시 계산해 남깁니다.
- **트리거 가격 유형**: `last`(최근 체결가) 사용 — 백테스트의 봉 고/저 터치와 가장 가깝습니다.
- **펀딩비·수수료**는 거래 기록에 반영하지 않습니다(백테스트와 동일하게 가격 변동만 기록).
- **보호주문 조회**: `GET /api/v5/trade/orders-algo-pending?ordType=oco` 결과가 비어 있으면 경고를 남기되 자동으로 주문을 넣지 않습니다(중복 OCO 로 반대 포지션이 열리는 것을 막기 위함). OKX API 스펙 변경으로 조회 방식이 달라지면 이 경고가 뜰 수 있으니 데모 앱에서 확인하세요.
- **단일 실행 보장**: 워크플로 `concurrency` 로 동시 실행을 막고, 상태 파일로 중복 진입을 방지합니다. 상태 커밋이 실패한 경우에도 거래소 포지션 확인으로 중복 진입을 막습니다.
- **미검증(데모 키 없이 작성)**: `paper_trade` 의 OKX Demo 사설 API 호출(주문·포지션·알고주문)은 이 저장소 작성 시점에 **실제 키로 실행해 보지 않았습니다**. 첫 `paper_trade` 실행 후 Job Summary 와 OKX 데모 화면을 꼭 대조하세요.
