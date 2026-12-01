"""Daily stock predictions, paper trading and their audit link (sprint S7a).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-01

- daily_predictions: one stored prediction per stock, trading day, horizon and model, with
  P(up), its rank that day, the model it came from and the beats_baseline marker copied from
  model_versions. The primary key is the dedupe rule, so a second run of `predict daily`
  inserts nothing and the append-only audit is written once.
- paper_runs and paper_trades: a SIMULATION of what the top-ranked predictions would have
  done after every charge, next to the equal-weight baseline over the same window. The
  project never places an order; nothing in these tables reaches a broker.

The audit trail itself gets NO new table: it reuses the append-only MongoDB collection
prediction_audit (market_intel.mongo.audit), which already ties a prediction to its SHAP
reasons, the news it used and - once, when the horizon has passed - its outcome.
daily_predictions.audit_id and paper_trades.audit_id point at that record.

mi_app gets its rights on the three tables (and their identity sequences) from the default
privileges set in 0002; the integration tests check this by acting as mi_app. Never run
downgrade on real data (only in CI): it drops all three tables.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: str | Sequence[str] | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "paper_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("horizon_days", sa.Integer(), nullable=False),
        sa.Column("universe", sa.Text(), nullable=False),
        sa.Column("capital", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("top_k", sa.Integer(), nullable=False),
        sa.Column("trades", sa.Integer(), nullable=False),
        sa.Column("open_trades", sa.Integer(), nullable=False),
        sa.Column("gross_profit", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("costs_paid", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("net_profit", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("net_return_pct", sa.Float(), nullable=False),
        sa.Column("baseline_return_pct", sa.Float(), nullable=True),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("capital > 0", name=op.f("ck_paper_runs_capital_positive")),
        sa.CheckConstraint("horizon_days > 0", name=op.f("ck_paper_runs_horizon_positive")),
        sa.CheckConstraint("top_k >= 1", name=op.f("ck_paper_runs_top_k_positive")),
        sa.CheckConstraint("trades >= 0 AND open_trades >= 0", name=op.f("ck_paper_runs_counts")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_runs")),
    )
    op.create_index(
        op.f("ix_paper_runs_trade_date"), "paper_runs", ["trade_date", "horizon_days"], unique=False
    )
    op.create_table(
        "daily_predictions",
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("horizon_days", sa.Integer(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("model_version", sa.Integer(), nullable=False),
        sa.Column("prediction_time", postgresql.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("feature_version", sa.Text(), nullable=False),
        sa.Column("p_up", sa.Float(), nullable=False),
        sa.Column("predicted_return", sa.Float(), nullable=True),
        sa.Column("signal", sa.Text(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("beats_baseline", sa.Boolean(), nullable=False),
        sa.Column("model_status", sa.Text(), nullable=False),
        sa.Column("audit_id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "model_status IN ('candidate', 'active', 'retired')",
            name=op.f("ck_daily_predictions_model_status"),
        ),
        sa.CheckConstraint(
            "signal IN ('up', 'down', 'hold')", name=op.f("ck_daily_predictions_signal")
        ),
        sa.CheckConstraint("horizon_days > 0", name=op.f("ck_daily_predictions_horizon_positive")),
        sa.CheckConstraint("p_up >= 0 AND p_up <= 1", name=op.f("ck_daily_predictions_p_up_range")),
        sa.CheckConstraint("rank >= 1", name=op.f("ck_daily_predictions_rank_positive")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_daily_predictions_instrument_id_instruments"),
        ),
        sa.PrimaryKeyConstraint(
            "instrument_id",
            "trade_date",
            "horizon_days",
            "model_name",
            name=op.f("pk_daily_predictions"),
        ),
    )
    op.create_index(
        op.f("ix_daily_predictions_trade_date"),
        "daily_predictions",
        ["trade_date", "horizon_days", "rank"],
        unique=False,
    )
    op.create_table(
        "paper_trades",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("instrument_id", sa.BigInteger(), nullable=False),
        sa.Column("trade_date", sa.Date(), nullable=False),
        sa.Column("side", sa.Text(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("p_up", sa.Float(), nullable=False),
        sa.Column("entry_date", sa.Date(), nullable=False),
        sa.Column("entry_price", sa.Numeric(precision=14, scale=4), nullable=False),
        sa.Column("exit_date", sa.Date(), nullable=True),
        sa.Column("exit_price", sa.Numeric(precision=14, scale=4), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("allocated", sa.Numeric(precision=16, scale=2), nullable=False),
        sa.Column("slippage_bps", sa.Float(), nullable=False),
        sa.Column("gross_profit", sa.Numeric(precision=16, scale=2), nullable=True),
        sa.Column("costs", sa.Numeric(precision=16, scale=2), nullable=True),
        sa.Column("net_profit", sa.Numeric(precision=16, scale=2), nullable=True),
        sa.Column("net_return_pct", sa.Float(), nullable=True),
        sa.Column("baseline_return_pct", sa.Float(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("audit_id", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "(status = 'open') = (exit_date IS NULL)"
            " AND (exit_date IS NULL) = (exit_price IS NULL)"
            " AND (exit_date IS NULL) = (net_profit IS NULL)",
            name=op.f("ck_paper_trades_open_has_no_exit"),
        ),
        sa.CheckConstraint("side IN ('long', 'short')", name=op.f("ck_paper_trades_side")),
        sa.CheckConstraint("status IN ('open', 'closed')", name=op.f("ck_paper_trades_status")),
        sa.CheckConstraint("quantity > 0", name=op.f("ck_paper_trades_quantity_positive")),
        sa.CheckConstraint("rank >= 1", name=op.f("ck_paper_trades_rank_positive")),
        sa.ForeignKeyConstraint(
            ["instrument_id"],
            ["instruments.id"],
            name=op.f("fk_paper_trades_instrument_id_instruments"),
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["paper_runs.id"],
            name=op.f("fk_paper_trades_run_id_paper_runs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_paper_trades")),
        sa.UniqueConstraint(
            "run_id", "instrument_id", name=op.f("uq_paper_trades_run_id_instrument_id")
        ),
    )
    op.create_index(
        op.f("ix_paper_trades_run_id"), "paper_trades", ["run_id", "rank"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_paper_trades_run_id"), table_name="paper_trades")
    op.drop_table("paper_trades")
    op.drop_index(op.f("ix_daily_predictions_trade_date"), table_name="daily_predictions")
    op.drop_table("daily_predictions")
    op.drop_index(op.f("ix_paper_runs_trade_date"), table_name="paper_runs")
    op.drop_table("paper_runs")
