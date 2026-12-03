"""trace — 운영자 추적(D5): 다른 은행 이체 상태 변화 · 허브 호출 원문

- interbank_status_events: 다른 은행 이체 상태 변화(없음 → SENDING → PENDING → COMPLETED/FAILED)와 사유.
- interbank_hub_exchanges: 다른 은행 이체에 관한 허브 호출(POST /v1/transfers · GET /v1/transfers/{id})의 서명된
  요청 · 응답 원문(SPEC 2.5 권장). X-Api-Key 는 가려서 남긴다.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "interbank_status_events",
        sa.Column("event_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("transfer_id", sa.String(length=36), nullable=False),
        sa.Column("from_status", sa.String(length=10), nullable=True),
        sa.Column("to_status", sa.String(length=10), nullable=False),
        sa.Column("reason", sa.String(length=300), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("event_id"),
    )
    op.create_index(
        "ix_interbank_status_events_transfer", "interbank_status_events", ["transfer_id", "event_id"], unique=False
    )
    op.create_table(
        "interbank_hub_exchanges",
        sa.Column("exchange_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("transfer_id", sa.String(length=36), nullable=False),
        sa.Column("method", sa.String(length=10), nullable=False),
        sa.Column("path", sa.String(length=200), nullable=False),
        sa.Column("request_headers", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("request_body", sa.Text(), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=True),
        sa.Column("response_headers", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("response_body", sa.Text(), nullable=False),
        sa.Column("verified", sa.Boolean(), nullable=True),
        sa.Column("error", sa.String(length=100), nullable=True),
        sa.Column("elapsed_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("exchange_id"),
    )
    op.create_index(
        "ix_interbank_hub_exchanges_transfer", "interbank_hub_exchanges", ["transfer_id", "exchange_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_interbank_hub_exchanges_transfer", table_name="interbank_hub_exchanges")
    op.drop_table("interbank_hub_exchanges")
    op.drop_index("ix_interbank_status_events_transfer", table_name="interbank_status_events")
    op.drop_table("interbank_status_events")
