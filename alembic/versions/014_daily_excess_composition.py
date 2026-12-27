from collections import defaultdict
from decimal import Decimal

import sqlalchemy as sa

from alembic import op
from app.shared.daily_excess_composition import (
    is_valid_structured_minutes,
    parse_daily_excess_reason_text,
)

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None

_CONSTRAINT_NAME = "ck_daily_summaries_excess_components_nonnegative"


def _backfill_adjustment_requests(bind: sa.Connection) -> None:
    rows = bind.execute(
        sa.text(
            "SELECT id, amount_minutes, reason_text "
            "FROM adjustment_requests "
            "WHERE adjustment_type = 'DAILY_EXCESS' "
            "AND amount_minutes IS NOT NULL "
            "AND work_excess_minutes IS NULL "
            "AND early_return_minutes IS NULL "
            "AND reason_text IS NOT NULL"
        )
    ).mappings().all()

    update_stmt = sa.text(
        "UPDATE adjustment_requests "
        "SET work_excess_minutes = :work, early_return_minutes = :early "
        "WHERE id = :id"
    )
    for row in rows:
        parsed = parse_daily_excess_reason_text(row["reason_text"], row["amount_minutes"])
        if parsed is not None:
            bind.execute(update_stmt, {"id": row["id"], "work": parsed[0], "early": parsed[1]})


def _backfill_daily_summaries(bind: sa.Connection) -> None:
    summaries = bind.execute(
        sa.text(
            "SELECT id, user_id, apuration_date, excess_minutes "
            "FROM daily_summaries "
            "WHERE excess_minutes > 0 "
            "AND work_excess_minutes = 0 "
            "AND early_return_minutes = 0"
        )
    ).mappings().all()
    if not summaries:
        return

    active_adjustments = bind.execute(
        sa.text(
            "SELECT user_id, target_date, amount_minutes, work_excess_minutes, early_return_minutes "
            "FROM adjustment_requests "
            "WHERE deleted_at IS NULL "
            "AND adjustment_type = 'DAILY_EXCESS'"
        )
    ).mappings().all()

    by_user_date: dict[tuple[object, object], list[sa.RowMapping]] = defaultdict(list)
    for adj in active_adjustments:
        by_user_date[(adj["user_id"], adj["target_date"])].append(adj)

    update_stmt = sa.text(
        "UPDATE daily_summaries "
        "SET work_excess_minutes = :work, early_return_minutes = :early "
        "WHERE id = :id"
    )
    for summary in summaries:
        candidates = by_user_date.get((summary["user_id"], summary["apuration_date"]), [])
        if len(candidates) != 1:
            continue
        adj = candidates[0]
        amount_minutes = adj["amount_minutes"]
        if amount_minutes is None:
            continue
        if not is_valid_structured_minutes(
            adj["work_excess_minutes"], adj["early_return_minutes"], amount_minutes
        ):
            continue
        if Decimal(amount_minutes) == Decimal(str(summary["excess_minutes"])):
            bind.execute(
                update_stmt,
                {
                    "id": summary["id"],
                    "work": int(adj["work_excess_minutes"]),
                    "early": int(adj["early_return_minutes"]),
                },
            )


def upgrade() -> None:
    op.add_column("adjustment_requests", sa.Column("work_excess_minutes", sa.Integer(), nullable=True))
    op.add_column("adjustment_requests", sa.Column("early_return_minutes", sa.Integer(), nullable=True))
    op.add_column(
        "daily_summaries",
        sa.Column("work_excess_minutes", sa.Numeric(14, 6), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "daily_summaries",
        sa.Column("early_return_minutes", sa.Numeric(14, 6), nullable=False, server_default=sa.text("0")),
    )
    op.create_check_constraint(
        _CONSTRAINT_NAME,
        "daily_summaries",
        "work_excess_minutes >= 0 AND early_return_minutes >= 0",
    )

    bind = op.get_bind()
    if isinstance(bind, sa.Connection):
        _backfill_adjustment_requests(bind)
        _backfill_daily_summaries(bind)


def downgrade() -> None:
    op.drop_constraint(_CONSTRAINT_NAME, "daily_summaries", type_="check")
    op.drop_column("daily_summaries", "early_return_minutes")
    op.drop_column("daily_summaries", "work_excess_minutes")
    op.drop_column("adjustment_requests", "early_return_minutes")
    op.drop_column("adjustment_requests", "work_excess_minutes")
