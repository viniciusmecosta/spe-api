import importlib.util
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.features.daily_summaries.daily_summary_models import DailySummary
from app.features.daily_summaries.daily_summary_repository import DailySummaryRepository
from app.features.daily_summaries.daily_summary_schemas import DaySummaryValues


def test_upsert_executes_in_the_given_session():
    session = MagicMock(spec=Session)
    DailySummaryRepository().upsert_sync(session, 3, date(2026, 10, 5), DaySummaryValues(480, 450, 480, 30, 0, 0, 0))
    session.execute.assert_called_once()


def test_day_summary_values_supports_7_and_9_positional_args():
    legacy = DaySummaryValues(480, 450, 480, 30, 0, 0, 0)
    assert legacy.work_excess_minutes == Decimal(0)
    assert legacy.early_return_minutes == Decimal(0)

    full = DaySummaryValues(480, 450, 480, Decimal("40.500000"), Decimal("10.000000"), 0, 0, Decimal("30.250000"), Decimal("10.250000"))
    assert full.work_excess_minutes == Decimal("30.250000")
    assert full.early_return_minutes == Decimal("10.250000")


def test_upsert_statement_includes_composition_columns():
    values = DaySummaryValues(
        worked_minutes=520,
        accounted_minutes=480,
        expected_minutes=480,
        excess_minutes=Decimal("40.500000"),
        authorized_excess_minutes=Decimal("0.000000"),
        missing_minutes=0,
        waiver_minutes=0,
        work_excess_minutes=Decimal("30.250000"),
        early_return_minutes=Decimal("10.250000"),
    )
    stmt = DailySummaryRepository._upsert_statement(3, date(2026, 10, 5), values)
    compiled = stmt.compile(dialect=postgresql.dialect())
    assert "work_excess_minutes" in str(compiled)
    assert "early_return_minutes" in str(compiled)
    assert compiled.params["work_excess_minutes"] == Decimal("30.250000")
    assert compiled.params["early_return_minutes"] == Decimal("10.250000")


def test_daily_summary_model_has_composition_columns_and_constraint():
    table = DailySummary.__table__
    assert "work_excess_minutes" in table.c
    assert "early_return_minutes" in table.c
    assert table.c.work_excess_minutes.nullable is False
    assert table.c.early_return_minutes.nullable is False
    constraint_names = {c.name for c in table.constraints}
    assert "ck_daily_summaries_excess_components_nonnegative" in constraint_names


def test_migration_014_backfill_populates_unambiguous_records_only(monkeypatch):
    mig_path = Path(__file__).resolve().parents[3] / "alembic" / "versions" / "014_daily_excess_composition.py"
    spec = importlib.util.spec_from_file_location("mig_014_test", mig_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(sa.text("""
            CREATE TABLE adjustment_requests (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                target_date DATE NOT NULL,
                adjustment_type TEXT NOT NULL,
                amount_minutes INTEGER,
                reason_text TEXT,
                deleted_at TEXT
            )
        """))
        conn.execute(sa.text("""
            CREATE TABLE daily_summaries (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                apuration_date DATE NOT NULL,
                excess_minutes NUMERIC(14, 6) NOT NULL DEFAULT 0
            )
        """))
        # 1: parseável exato (30 + 10 = 40)
        conn.execute(sa.text("""
            INSERT INTO adjustment_requests (id, user_id, target_date, adjustment_type, amount_minutes, reason_text, deleted_at)
            VALUES (1, 10, '2026-05-01', 'DAILY_EXCESS', 40,
                    'Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado', NULL)
        """))
        # 2: ambíguo / soma inconsistente (30 + 10 != 50) -> fica NULL
        conn.execute(sa.text("""
            INSERT INTO adjustment_requests (id, user_id, target_date, adjustment_type, amount_minutes, reason_text, deleted_at)
            VALUES (2, 10, '2026-05-02', 'DAILY_EXCESS', 50,
                    'Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado', NULL)
        """))
        # 3 e 4: duplicados ativos para o mesmo user/date -> resumo fica 0/0
        conn.execute(sa.text("""
            INSERT INTO adjustment_requests (id, user_id, target_date, adjustment_type, amount_minutes, reason_text, deleted_at)
            VALUES (3, 10, '2026-05-03', 'DAILY_EXCESS', 20,
                    'Excedente automático detectado: 20min de jornada excedente', NULL),
                   (4, 10, '2026-05-03', 'DAILY_EXCESS', 20,
                    'Excedente automático detectado: 10min de jornada excedente, 10min de almoço adiantado', NULL)
        """))
        # 5: único ativo, mas excesso no resumo é 40.5 != 40 -> resumo fica 0/0
        conn.execute(sa.text("""
            INSERT INTO adjustment_requests (id, user_id, target_date, adjustment_type, amount_minutes, reason_text, deleted_at)
            VALUES (5, 10, '2026-05-04', 'DAILY_EXCESS', 40,
                    'Excedente automático detectado: 25min de jornada excedente, 15min de almoço adiantado', NULL)
        """))
        conn.execute(sa.text("""
            INSERT INTO daily_summaries (id, user_id, apuration_date, excess_minutes)
            VALUES (1, 10, '2026-05-01', 40),
                   (2, 10, '2026-05-02', 50),
                   (3, 10, '2026-05-03', 20),
                   (4, 10, '2026-05-04', 40.5)
        """))

        fake_op = MagicMock()
        fake_op.get_bind.return_value = conn
        fake_op.add_column.side_effect = lambda tbl, col: conn.execute(
            sa.text(
                f"ALTER TABLE {tbl} ADD COLUMN {col.name} "
                f"{'INTEGER' if isinstance(col.type, sa.Integer) else 'NUMERIC(14, 6) NOT NULL DEFAULT 0'}"
            )
        )
        monkeypatch.setattr(mod, "op", fake_op)
        mod.upgrade()

        adj_rows = {
            row["id"]: (row["work_excess_minutes"], row["early_return_minutes"])
            for row in conn.execute(
                sa.text("SELECT id, work_excess_minutes, early_return_minutes FROM adjustment_requests")
            ).mappings()
        }
        assert adj_rows[1] == (30, 10)
        assert adj_rows[2] == (None, None)
        assert adj_rows[3] == (20, 0)
        assert adj_rows[4] == (10, 10)
        assert adj_rows[5] == (25, 15)

        sum_rows = {
            row["id"]: (Decimal(str(row["work_excess_minutes"])), Decimal(str(row["early_return_minutes"])))
            for row in conn.execute(
                sa.text("SELECT id, work_excess_minutes, early_return_minutes FROM daily_summaries")
            ).mappings()
        }
        assert sum_rows[1] == (Decimal(30), Decimal(10))
        assert sum_rows[2] == (Decimal(0), Decimal(0))
        assert sum_rows[3] == (Decimal(0), Decimal(0))
        assert sum_rows[4] == (Decimal(0), Decimal(0))
