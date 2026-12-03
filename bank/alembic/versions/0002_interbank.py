"""interbank — 계좌번호 · 타행 송금 중간 계정 · 다른 은행 이체(보냄 · 받음)

- accounts.account_number: 허브 · 다른 은행이 쓰는 계좌번호(UNIQUE). 기존 행은 시퀀스로 채우고,
  시드 계좌(demo-acc-1 …)는 정해 둔 번호(seed.ACCOUNT_NUMBERS)로 바꾼다.
- transactions.interbank_transfer_id: 다른 은행 이체(보냄 · 되돌림 · 받음)의 허브 transfer_id.
- internal_accounts(+ 타행 송금 중간 계정 한 행), interbank_transfers, interbank_received.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# seed.py 의 ACCOUNT_NUMBERS 와 같은 값(마이그레이션은 앱 코드를 import 하지 않는다)
SEED_ACCOUNT_NUMBERS = {
    "demo-acc-1": "901-0001-01",
    "demo-acc-2": "901-0001-02",
    "demo-acc-3": "901-0002-01",
    "demo-acc-4": "901-0003-01",
    "demo-acc-5": "901-0001-03",
}


def upgrade() -> None:
    op.execute("CREATE SEQUENCE IF NOT EXISTS account_number_seq")
    # 기본값이 nextval(휘발성)이라 기존 행마다 다른 번호가 들어간다(테이블 재작성).
    op.add_column(
        "accounts",
        sa.Column(
            "account_number",
            sa.String(length=20),
            server_default=sa.text("'901-9' || lpad(nextval('account_number_seq')::text, 7, '0')"),
            nullable=False,
        ),
    )
    op.create_unique_constraint("uq_accounts_account_number", "accounts", ["account_number"])
    for account_id, number in SEED_ACCOUNT_NUMBERS.items():
        op.execute(
            sa.text("UPDATE accounts SET account_number = :n WHERE account_id = :a").bindparams(
                n=number, a=account_id
            )
        )

    op.add_column("transactions", sa.Column("interbank_transfer_id", sa.String(length=36), nullable=True))
    op.create_index(
        "ix_transactions_interbank_transfer_id", "transactions", ["interbank_transfer_id"], unique=False
    )

    op.create_table(
        "internal_accounts",
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=50), nullable=False),
        sa.Column("balance", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("balance >= 0", name="ck_internal_accounts_balance_non_negative"),
        sa.PrimaryKeyConstraint("code"),
    )
    op.execute(
        "INSERT INTO internal_accounts (code, name, balance) "
        "VALUES ('INTERBANK_SUSPENSE', '타행 송금 중간 계정', 0) ON CONFLICT DO NOTHING"
    )

    op.create_table(
        "interbank_transfers",
        sa.Column("transfer_id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=255), nullable=False),
        sa.Column("from_account_id", sa.String(length=64), nullable=False),
        sa.Column("from_account_number", sa.String(length=20), nullable=False),
        sa.Column("sender_name", sa.String(length=50), nullable=False),
        sa.Column("to_bank", sa.String(length=3), nullable=False),
        sa.Column("to_account", sa.String(length=50), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("memo", sa.String(length=100), nullable=False),
        sa.Column("expected_holder_name", sa.String(length=50), nullable=False),
        sa.Column("holder_name", sa.String(length=50), nullable=True),
        sa.Column("status", sa.String(length=10), nullable=False),
        sa.Column("fail_code", sa.String(length=40), nullable=True),
        sa.Column("fail_message", sa.String(length=300), nullable=True),
        sa.Column("hub_attempts", sa.Integer(), nullable=False),
        sa.Column("needs_review", sa.Boolean(), nullable=False),
        sa.Column("next_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("amount > 0", name="ck_interbank_transfers_amount_positive"),
        sa.ForeignKeyConstraint(["from_account_id"], ["accounts.account_id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.PrimaryKeyConstraint("transfer_id"),
    )
    op.create_index("ix_interbank_transfers_open", "interbank_transfers", ["status", "next_check_at"], unique=False)
    op.create_index(
        "ix_interbank_transfers_from_created", "interbank_transfers", ["from_account_id", "created_at"], unique=False
    )

    op.create_table(
        "interbank_received",
        sa.Column("transfer_id", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.String(length=64), nullable=False),
        sa.Column("to_account", sa.String(length=50), nullable=False),
        sa.Column("amount", sa.BigInteger(), nullable=False),
        sa.Column("from_bank", sa.String(length=3), nullable=False),
        sa.Column("from_bank_name", sa.String(length=50), nullable=False),
        sa.Column("from_account", sa.String(length=50), nullable=False),
        sa.Column("sender_name", sa.String(length=50), nullable=False),
        sa.Column("memo", sa.String(length=100), nullable=False),
        sa.Column("holder_name", sa.String(length=50), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount > 0", name="ck_interbank_received_amount_positive"),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.account_id"]),
        sa.PrimaryKeyConstraint("transfer_id"),
    )


def downgrade() -> None:
    op.drop_table("interbank_received")
    op.drop_index("ix_interbank_transfers_from_created", table_name="interbank_transfers")
    op.drop_index("ix_interbank_transfers_open", table_name="interbank_transfers")
    op.drop_table("interbank_transfers")
    op.drop_table("internal_accounts")
    op.drop_index("ix_transactions_interbank_transfer_id", table_name="transactions")
    op.drop_column("transactions", "interbank_transfer_id")
    op.drop_constraint("uq_accounts_account_number", "accounts", type_="unique")
    op.drop_column("accounts", "account_number")
    op.execute("DROP SEQUENCE IF EXISTS account_number_seq")
