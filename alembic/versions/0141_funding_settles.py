"""정산마다 전 종목 펀딩 가운데값 — `market_funding_settles` (2026-11-29 · T1060).

Note:
    시장 펀딩 순위(보유 일부 확정 선언이 읽는 시장 값)의 재료다. 정산 한 번에 한 줄 · 같은 줄은 한
    번만 적는다(재현). 값은 부동소수 셈의 정확한 십진 표현이라 자릿수 제한 없는 numeric 이다.

Revision ID: 0141_funding_settles
Revises: 0140_announcement_events
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0141_funding_settles"
down_revision: str | None = "0140_announcement_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """표 하나를 만든다."""
    op.create_table(
        "market_funding_settles",
        sa.Column("market", sa.Text(), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("median", sa.Numeric(), nullable=True),
        sa.Column("symbols", sa.Integer(), nullable=False),
        sa.Column(
            "computed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("market", "settled_at", name="pk_market_funding_settles"),
    )


def downgrade() -> None:
    """표를 지운다."""
    op.drop_table("market_funding_settles")
