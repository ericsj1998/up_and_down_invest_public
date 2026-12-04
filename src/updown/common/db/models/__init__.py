"""§9 전 테이블 ORM (spec §9 — 20개).

**이 모듈을 import 하면 `Base.metadata` 가 완성된다.** Alembic `env.py` 와
`tests/test_migrations.py` 가 이 사실에 의존하므로, 새 모델 파일을 추가하면
여기 import 도 함께 추가해야 한다. 빠뜨리면 autogenerate 가 그 테이블을
"삭제 대상"으로 인식한다.
"""

from updown.common.db.models.accounts import (
    Account,
    AccountContact,
    AiParticipant,
    ApiToken,
    AssistantDraft,
    ChatThread,
    MarketGrantRow,
    PlaybookGrantRow,
    RoleCollection,
)
from updown.common.db.models.analysis import AnalysisReport, Structure
from updown.common.db.models.fundamentals import FinancialFactRow
from updown.common.db.models.market import (
    AnnouncementEvent,
    AnnouncementFeed,
    Candle,
    CandleQualityIssue,
    MarketBreadthDay,
    MarketDailyClose,
    MarketFundingSettle,
)
from updown.common.db.models.master import Instrument
from updown.common.db.models.ops import (
    AppSetting,
    EventLog,
    StockPaperAccount,
    UniverseSnapshotRow,
)
from updown.common.db.models.walkforward import (
    WalkforwardCalibration,
    WalkforwardOrder,
    WalkforwardRun,
    WalkforwardTrade,
)

__all__ = [
    "Account",
    "AccountContact",
    "AiParticipant",
    "AnalysisReport",
    "AnnouncementEvent",
    "AnnouncementFeed",
    "ApiToken",
    "AppSetting",
    "AssistantDraft",
    "Candle",
    "CandleQualityIssue",
    "ChatThread",
    "EventLog",
    "FinancialFactRow",
    "Instrument",
    "MarketBreadthDay",
    "MarketDailyClose",
    "MarketFundingSettle",
    "MarketGrantRow",
    "PlaybookGrantRow",
    "RoleCollection",
    "StockPaperAccount",
    "Structure",
    "UniverseSnapshotRow",
    "WalkforwardCalibration",
    "WalkforwardOrder",
    "WalkforwardRun",
    "WalkforwardTrade",
]

#: spec §9 가 규정한 테이블 수.
SPEC_9_TABLE_COUNT = 20

#: 모의 라이브 판 영속화 (T16 ②) — `wf_runs` · `wf_trades` · `wf_orders` + `wf_calibration`
#: (T185 교정 원장 · 2026-08-31).
#:
#: ⚠️ **§9 밖이다.** 스펙이 규정한 20개와 섞어 세면 "§9 를 다 만들었나"에 답할 수 없다.
WALKFORWARD_TABLE_COUNT = 4

#: 앱 전체가 공유하는 설정 (T21 ⑦) — `app_settings`.
#:
#: ⚠️ **§9 밖이고 판별 표도 아니다.** 금고 한도처럼 *"모든 판에 같이 걸리는 값"* 이
#: 여기 산다 — 판 표에 두면 판마다 다른 한도가 생겨 금고가 배로 탄다.
SETTINGS_TABLE_COUNT = 1

#: 로그인 계정 (T37 · 2026-08-29) — `accounts`. §9 의 `users` 와 다르다: 구글 이메일 · 등급 · 승인.
#: + `account_contacts`(T227 · 0110 · 보류 문의) + `role_collections`(T228 · 0112 · 권한 묶음).
#: ⚠️ 두 표를 더하고 여기를 안 올려 2026-09-07~08 CI 가 붉었다 (1.3.1 에서 고침).
#: + `playbook_grants`(T230 · 0115 · 매매법별 권한 덮어쓰기).
#: + `market_grants`(T242 · 0119 · 시장 갈래별 권한 덮어쓰기).
#: + `assistant_drafts`(T247 · 0121 · 온보딩 위저드 초안 — 사람마다 한 행 · 계정 저장소와 같은 축).
#: + `chat_threads`(T248 · 0122 · AI 채팅 대화 — 사람마다 여럿).
#: + `ai_participants`(T249 · 0123 · AI 토너먼트 참가자 — 모델 x 프롬프트 해시 x 스냅샷 · 얼린 행).
ACCOUNTS_TABLE_COUNT = 9

#: `tests/test_migrations.py` 가 실제 DB 와 대조하는 총합.
#:
#: 🔴 표를 더하면 **여기도 더한다** — 2026-09-04 까지 두 표(`wf_calibration` · `accounts`)가 빠진 채
#: 24 로 남아 `make ci` 가 빨간 상태였다. 이 합이 곧 "모델 = 마이그레이션 = DB" 의 대조표다.
#: `stock_paper_accounts`(T240 · 0118 · 주식 페이퍼 계좌 — 시장당 JSONB 한 행).
STOCK_PAPER_TABLE_COUNT = 1

#: `financial_facts`(T243 · 0120 · 공시 사실 원자료 — 지표가 아니라 사실). §9 밖.
FUNDAMENTALS_TABLE_COUNT = 1

#: 0129(1.7.0 · T269 #4 · 사용자 결정 2026-09-11)가 지운 죽은 표 — §9 파이프라인 6표
#: (`trade_proposals` · `approved_orders` · `orders` · `positions` · `transitions` ·
#: `risk_plan_revisions`) + `users` 와 그것을 참조하던 7표. 전부 0행·코드 참조 0 이었다.
#: 모델은 지웠는데 이 합을 안 내려 CI 가 붉었다(2026-09-11 · `assert 22 == 36`).
DROPPED_DEAD_TABLE_COUNT = 14

#: `universe_snapshots`(T758 · 0136 · 분기 우주 스냅샷 — 더하기만 · 트리거로 고침 · 지움 막음). §9
#: 밖.
UNIVERSE_TABLE_COUNT = 1

#: `playbook_decls`(T349 · 0134 · DB 저장 매매법 선언). 합에서 빠져 있었다 — 0136 을 더하다 찾음
#: (2026-11-04 · `assert 24 == 23`).
PLAYBOOK_DECLS_TABLE_COUNT = 1

EXPECTED_TABLE_COUNT = (
    SPEC_9_TABLE_COUNT
    + WALKFORWARD_TABLE_COUNT
    + SETTINGS_TABLE_COUNT
    + ACCOUNTS_TABLE_COUNT
    + STOCK_PAPER_TABLE_COUNT
    + FUNDAMENTALS_TABLE_COUNT
    + UNIVERSE_TABLE_COUNT
    + PLAYBOOK_DECLS_TABLE_COUNT
    - DROPPED_DEAD_TABLE_COUNT
)
