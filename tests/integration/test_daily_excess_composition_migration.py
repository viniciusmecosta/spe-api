from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import psycopg2
import pytest
from alembic.config import Config
from sqlalchemy.engine import make_url

from alembic import command

CONSTRAINT_NAME = "ck_daily_summaries_excess_components_nonnegative"


def _alembic_config() -> Config:
    return Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))


def _sync_url(pg_url: str) -> str:
    return make_url(pg_url).set(drivername="postgresql").render_as_string(hide_password=False)


def test_daily_excess_composition_schema_constraint_and_backfill(pg_url):
    config = _alembic_config()
    url = _sync_url(pg_url)

    # 1. Upgrade em banco novo -> head >= '014', tipos, nulabilidade, default e constraint.
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        version_row = cur.fetchone()
        assert version_row is not None and version_row[0] >= "014"

        cur.execute(
            """
            SELECT table_name, column_name, data_type, is_nullable,
                   numeric_precision, numeric_scale, column_default
            FROM information_schema.columns
            WHERE (table_name = 'adjustment_requests' AND column_name IN ('work_excess_minutes', 'early_return_minutes'))
               OR (table_name = 'daily_summaries' AND column_name IN ('work_excess_minutes', 'early_return_minutes'))
            ORDER BY table_name, column_name
            """
        )
        cols = {(r[0], r[1]): r[2:] for r in cur.fetchall()}
        assert len(cols) == 4

        for col in ("work_excess_minutes", "early_return_minutes"):
            data_type, is_nullable, _prec, _scale, _default = cols[("adjustment_requests", col)]
            assert data_type == "integer"
            assert is_nullable == "YES"

            data_type, is_nullable, prec, scale, default = cols[("daily_summaries", col)]
            assert data_type == "numeric"
            assert prec == 14
            assert scale == 6
            assert is_nullable == "NO"
            assert default is not None and "0" in default

        cur.execute(
            "SELECT conname, contype FROM pg_constraint WHERE conname = %s",
            (CONSTRAINT_NAME,),
        )
        assert cur.fetchone() == (CONSTRAINT_NAME, "c")

        cur.execute("INSERT INTO users (username) VALUES ('constraint_check') RETURNING id")
        check_user_id = cur.fetchone()[0]

    # Verifica que a constraint bloqueia valores negativos.
    for bad_work, bad_early in ((-1, 0), (0, -1)):
        with psycopg2.connect(url) as conn:
            conn.autocommit = False
            with conn.cursor() as cur:
                with pytest.raises(psycopg2.errors.CheckViolation) as exc_info:
                    cur.execute(
                        """
                        INSERT INTO daily_summaries
                            (user_id, apuration_date, excess_minutes, work_excess_minutes, early_return_minutes)
                        VALUES (%s, '2026-01-01', 10, %s, %s)
                        """,
                        (check_user_id, bad_work, bad_early),
                    )
                assert CONSTRAINT_NAME in str(exc_info.value)
            conn.rollback()

    # 2. Downgrade para '013' e inserção de dados legados sintéticos.
    command.downgrade(config, "013")
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        assert cur.fetchone() == ("013",)

        cur.execute("INSERT INTO users (username) VALUES ('legacy_user') RETURNING id")
        user_id = cur.fetchone()[0]

        deleted_ts = datetime(2026, 2, 10, 12, 0, tzinfo=UTC)
        cases = [
            # (tag, adj_type, target_date, amount_minutes, reason_text, deleted_at, summary_excess)
            (
                "two_parts",
                "DAILY_EXCESS",
                date(2026, 2, 1),
                40,
                "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
                None,
                Decimal(40),
            ),
            (
                "work_only",
                "DAILY_EXCESS",
                date(2026, 2, 2),
                40,
                "Excedente automático detectado: 40min de jornada excedente",
                None,
                Decimal(40),
            ),
            (
                "early_only",
                "DAILY_EXCESS",
                date(2026, 2, 3),
                15,
                "Excedente automático detectado: 15min de almoço adiantado",
                None,
                Decimal(15),
            ),
            (
                "invalid_text",
                "DAILY_EXCESS",
                date(2026, 2, 4),
                20,
                "Motivo livre",
                None,
                Decimal(20),
            ),
            (
                "divergent_total",
                "DAILY_EXCESS",
                date(2026, 2, 5),
                50,
                "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
                None,
                Decimal(50),
            ),
            (
                "soft_deleted",
                "DAILY_EXCESS",
                date(2026, 2, 6),
                40,
                "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
                deleted_ts,
                Decimal(40),
            ),
            (
                "waiver",
                "WAIVER",
                date(2026, 2, 7),
                60,
                "Excedente automático detectado: 30min de jornada excedente, 30min de almoço adiantado",
                None,
                None,
            ),
        ]

        adj_ids: dict[str, int] = {}
        summary_ids: dict[str, int] = {}
        for tag, adj_type, target_date, amount, reason, deleted_at, summary_excess in cases:
            cur.execute(
                """
                INSERT INTO adjustment_requests
                    (user_id, adjustment_type, target_date, amount_minutes, reason_text, deleted_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (user_id, adj_type, target_date, amount, reason, deleted_at),
            )
            adj_ids[tag] = cur.fetchone()[0]
            if summary_excess is not None:
                cur.execute(
                    """
                    INSERT INTO daily_summaries
                        (user_id, apuration_date, worked_minutes, expected_minutes, excess_minutes)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (user_id, target_date, Decimal(480) + summary_excess, Decimal(480), summary_excess),
                )
                summary_ids[tag] = cur.fetchone()[0]

    def _assert_upgraded_state():
        with psycopg2.connect(url) as conn, conn.cursor() as cur:
            cur.execute("SELECT version_num FROM alembic_version")
            version_row = cur.fetchone()
            assert version_row is not None and version_row[0] >= "014"

            cur.execute(
                """
                SELECT id, adjustment_type, target_date, amount_minutes, reason_text,
                       work_excess_minutes, early_return_minutes
                FROM adjustment_requests
                """
            )
            adj_rows = {row[0]: row for row in cur.fetchall()}

            expected_adj = {
                "two_parts": (40, 30, 10),
                "work_only": (40, 40, 0),
                "early_only": (15, 0, 15),
                "invalid_text": (20, None, None),
                "divergent_total": (50, None, None),
                "soft_deleted": (40, 30, 10),
                "waiver": (60, None, None),
            }
            for tag, (exp_amount, exp_work, exp_early) in expected_adj.items():
                row = adj_rows[adj_ids[tag]]
                assert row[3] == exp_amount, f"{tag}: amount_minutes alterado"
                assert (row[5], row[6]) == (exp_work, exp_early), f"{tag}: composição inesperada"

            # Garante que reason_text foi preservado
            assert adj_rows[adj_ids["invalid_text"]][4] == "Motivo livre"
            assert adj_rows[adj_ids["waiver"]][1] == "WAIVER"

            cur.execute(
                """
                SELECT id, excess_minutes, worked_minutes, expected_minutes,
                       work_excess_minutes, early_return_minutes
                FROM daily_summaries
                """
            )
            sum_rows = {row[0]: row for row in cur.fetchall()}
            expected_sum = {
                "two_parts": (Decimal(40), Decimal(30), Decimal(10)),
                "work_only": (Decimal(40), Decimal(40), Decimal(0)),
                "early_only": (Decimal(15), Decimal(0), Decimal(15)),
                "invalid_text": (Decimal(20), Decimal(0), Decimal(0)),
                "divergent_total": (Decimal(50), Decimal(0), Decimal(0)),
                # Soft-deleted NÃO pode contaminar daily_summaries!
                "soft_deleted": (Decimal(40), Decimal(0), Decimal(0)),
            }
            for tag, (exp_exc, exp_work, exp_early) in expected_sum.items():
                row = sum_rows[summary_ids[tag]]
                assert row[1] == exp_exc
                assert row[2] == Decimal(480) + exp_exc
                assert row[3] == Decimal(480)
                assert row[4] == exp_work, f"{tag}: daily_summary work_excess_minutes inesperado"
                assert row[5] == exp_early, f"{tag}: daily_summary early_return_minutes inesperado"

    # 3. Upgrade -> '014' e verificação do backfill.
    command.upgrade(config, "head")
    _assert_upgraded_state()

    # 4. Downgrade -> '013' e verificação de remoção das colunas/constraint e preservação dos dados.
    command.downgrade(config, "013")
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT version_num FROM alembic_version")
        assert cur.fetchone() == ("013",)

        cur.execute(
            """
            SELECT COUNT(*)
            FROM information_schema.columns
            WHERE table_name IN ('adjustment_requests', 'daily_summaries')
              AND column_name IN ('work_excess_minutes', 'early_return_minutes')
            """
        )
        assert cur.fetchone() == (0,)

        cur.execute(
            "SELECT COUNT(*) FROM pg_constraint WHERE conname = %s",
            (CONSTRAINT_NAME,),
        )
        assert cur.fetchone() == (0,)

        cur.execute("SELECT id, amount_minutes, reason_text FROM adjustment_requests")
        preserved_adj = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
        assert preserved_adj[adj_ids["two_parts"]][0] == 40
        assert preserved_adj[adj_ids["invalid_text"]] == (20, "Motivo livre")
        assert preserved_adj[adj_ids["divergent_total"]][0] == 50
        assert preserved_adj[adj_ids["waiver"]][0] == 60

        cur.execute("SELECT id, excess_minutes FROM daily_summaries")
        preserved_sum = {row[0]: row[1] for row in cur.fetchall()}
        assert preserved_sum[summary_ids["two_parts"]] == Decimal(40)
        assert preserved_sum[summary_ids["soft_deleted"]] == Decimal(40)

    # 5. Re-upgrade limpo -> '014' e consistência dos dados.
    command.upgrade(config, "head")
    _assert_upgraded_state()


def test_daily_excess_backfill_skips_day_with_parseable_and_ambiguous_active_adjustments(pg_url):
    config = _alembic_config()
    url = _sync_url(pg_url)

    command.downgrade(config, "013")
    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO users (username) VALUES ('ambiguous_pair_user') RETURNING id")
        user_id = cur.fetchone()[0]

        target_date = date(2026, 2, 15)
        cur.execute(
            """
            INSERT INTO adjustment_requests
                (user_id, adjustment_type, target_date, amount_minutes, reason_text, deleted_at)
            VALUES
                (%s, 'DAILY_EXCESS', %s, 40, 'Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado', NULL),
                (%s, 'DAILY_EXCESS', %s, 40, 'Motivo livre', NULL)
            """,
            (user_id, target_date, user_id, target_date),
        )
        cur.execute(
            """
            INSERT INTO daily_summaries
                (user_id, apuration_date, worked_minutes, expected_minutes, excess_minutes)
            VALUES (%s, %s, 520, 480, 40)
            RETURNING id
            """,
            (user_id, target_date),
        )
        summary_id = cur.fetchone()[0]

    command.upgrade(config, "head")

    with psycopg2.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT work_excess_minutes, early_return_minutes FROM daily_summaries WHERE id = %s",
            (summary_id,),
        )
        assert cur.fetchone() == (Decimal(0), Decimal(0))
