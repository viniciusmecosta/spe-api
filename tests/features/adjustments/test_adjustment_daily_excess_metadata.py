from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import event, select

from app.core.config import settings
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_schemas import AdjustmentRequestResponse
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.daily_summaries.daily_summary_models import DailySummary
from app.features.payroll.payroll_models import PayrollClosure
from app.features.payroll.payroll_repository import async_payroll_repository
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_models import User
from app.main import app  # noqa: F401 - garante registro de todos os modelos no metadata
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType, UserRole

TZ = ZoneInfo(settings.TIMEZONE)


def _count_queries(async_session):
    """Context manager counting SQL statements executed on the underlying sync engine."""
    sync_engine = async_session.get_bind()
    statements: list[str] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    class Counter:
        def __enter__(self):
            event.listen(sync_engine, "before_cursor_execute", listener)
            return statements

        def __exit__(self, exc_type, exc, tb):
            event.remove(sync_engine, "before_cursor_execute", listener)

    return Counter()


@pytest_asyncio.fixture
async def seeded_users(async_db_session):
    emp = User(
        id=1,
        username="emp1",
        name="Colaborador Um",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    emp2 = User(
        id=2,
        username="emp2",
        name="Colaborador Dois",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    mgr = User(
        id=3,
        username="mgr1",
        name="Gestor Um",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    async_db_session.add_all([emp, emp2, mgr])
    await async_db_session.commit()
    return {"emp": emp, "emp2": emp2, "mgr": mgr}


def _make_daily_excess(
    *,
    adj_id: int,
    user_id: int = 1,
    target_date: date,
    amount_minutes: int | None = 40,
    approved_amount_minutes: int | None = None,
    work_excess_minutes: int | None = 30,
    early_return_minutes: int | None = 10,
    status: AdjustmentStatus = AdjustmentStatus.PENDING,
    reason_text: str | None = "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
    manager_id: int | None = None,
) -> AdjustmentRequest:
    return AdjustmentRequest(
        id=adj_id,
        user_id=user_id,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=target_date,
        amount_minutes=amount_minutes,
        approved_amount_minutes=approved_amount_minutes,
        work_excess_minutes=work_excess_minutes,
        early_return_minutes=early_return_minutes,
        status=status,
        reason_text=reason_text,
        manager_id=manager_id,
        created_at=datetime(target_date.year, target_date.month, target_date.day, 18, 0, tzinfo=TZ),
    )


@pytest.mark.asyncio
async def test_get_closed_periods_empty_executes_zero_queries(async_db_session):
    with _count_queries(async_db_session) as queries:
        result = await async_payroll_repository.get_closed_periods(async_db_session, [])
    assert result == set()
    assert len(queries) == 0


@pytest.mark.asyncio
async def test_get_closed_periods_filters_active_closed_in_single_query(async_db_session, seeded_users):
    mgr_id = seeded_users["mgr"].id
    async_db_session.add_all([
        PayrollClosure(year=2024, month=5, is_closed=True, closed_by_user_id=mgr_id),
        PayrollClosure(year=2025, month=12, is_closed=False, closed_by_user_id=mgr_id),
        PayrollClosure(
            year=2026,
            month=1,
            is_closed=True,
            closed_by_user_id=mgr_id,
            deleted_at=datetime(2026, 2, 1, 10, 0, tzinfo=timezone.utc),
        ),
        PayrollClosure(year=2026, month=3, is_closed=True, closed_by_user_id=mgr_id),
    ])
    await async_db_session.commit()

    periods = [(2024, 5), (2024, 5), (2025, 12), (2026, 1), (2026, 2), (2026, 3)]
    with _count_queries(async_db_session) as queries:
        closed = await async_payroll_repository.get_closed_periods(async_db_session, periods)

    assert len(queries) == 1
    assert closed == {(2024, 5), (2026, 3)}


@pytest.mark.asyncio
async def test_daily_excess_metadata_pending_and_partial_approval(async_db_session, seeded_users):
    target = date(2026, 5, 10)
    adj = _make_daily_excess(
        adj_id=1,
        target_date=target,
        amount_minutes=40,
        work_excess_minutes=30,
        early_return_minutes=10,
        status=AdjustmentStatus.PENDING,
    )
    summary = DailySummary(
        user_id=1,
        apuration_date=target,
        worked_minutes=Decimal("520.000000"),
        accounted_minutes=Decimal("480.000000"),
        expected_minutes=Decimal("480.000000"),
        excess_minutes=Decimal("40.000000"),
        work_excess_minutes=Decimal("30.000000"),
        early_return_minutes=Decimal("10.000000"),
        authorized_excess_minutes=Decimal("0.000000"),
        missing_minutes=Decimal("0.000000"),
        waiver_minutes=Decimal("0.000000"),
    )
    async_db_session.add_all([adj, summary])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    enriched = await service.get_all_enriched(limit=10)
    resp = AdjustmentRequestResponse.model_validate(enriched[0])

    assert resp.manager_name is None
    assert resp.amount_minutes == 40
    assert resp.approved_amount_minutes is None
    assert resp.metadata_info == {
        "tempo_excedente_minutos": 40,
        "tempo_aprovado_minutos": None,
        "motivo": adj.reason_text,
        "jornada_excedente_minutos": 30,
        "almoco_adiantado_minutos": 10,
        "trabalhado_minutos": 520,
        "expediente_previsto_minutos": 480,
        "periodo_fechado": False,
    }

    # Partial approval: 30 approved, original components remain 30 and 10
    adj.status = AdjustmentStatus.APPROVED
    adj.approved_amount_minutes = 30
    adj.manager_id = seeded_users["mgr"].id
    await async_db_session.commit()
    async_db_session.expire_all()

    enriched_after = await service.get_all_enriched(limit=10)
    resp_after = AdjustmentRequestResponse.model_validate(enriched_after[0])
    assert resp_after.manager_name == "Gestor Um"
    assert resp_after.approved_amount_minutes == 30
    assert resp_after.metadata_info["tempo_excedente_minutos"] == 40
    assert resp_after.metadata_info["tempo_aprovado_minutos"] == 30
    assert resp_after.metadata_info["jornada_excedente_minutos"] == 30
    assert resp_after.metadata_info["almoco_adiantado_minutos"] == 10
    assert resp_after.metadata_info["trabalhado_minutos"] == 520
    assert resp_after.metadata_info["expediente_previsto_minutos"] == 480
    assert resp_after.metadata_info["periodo_fechado"] is False


@pytest.mark.asyncio
async def test_daily_excess_metadata_missing_and_zero_daily_summary(async_db_session, seeded_users):
    d_missing = date(2026, 6, 1)
    d_zero = date(2026, 6, 2)
    adj_missing = _make_daily_excess(adj_id=10, target_date=d_missing)
    adj_zero = _make_daily_excess(adj_id=11, target_date=d_zero)
    summary_zero = DailySummary(
        user_id=1,
        apuration_date=d_zero,
        worked_minutes=Decimal("0.000000"),
        accounted_minutes=Decimal("0.000000"),
        expected_minutes=Decimal("0.000000"),
        excess_minutes=Decimal("0.000000"),
        work_excess_minutes=Decimal("0.000000"),
        early_return_minutes=Decimal("0.000000"),
        authorized_excess_minutes=Decimal("0.000000"),
        missing_minutes=Decimal("0.000000"),
        waiver_minutes=Decimal("0.000000"),
    )
    async_db_session.add_all([adj_missing, adj_zero, summary_zero])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    items = await service.get_all_enriched(order_by="target_date", order_direction="asc")
    by_id = {i.id: AdjustmentRequestResponse.model_validate(i) for i in items}

    assert by_id[10].metadata_info["trabalhado_minutos"] is None
    assert by_id[10].metadata_info["expediente_previsto_minutos"] is None
    assert by_id[11].metadata_info["trabalhado_minutos"] == 0
    assert by_id[11].metadata_info["expediente_previsto_minutos"] == 0


@pytest.mark.asyncio
async def test_daily_excess_metadata_payroll_closure_states_multiple_years(async_db_session, seeded_users):
    mgr_id = seeded_users["mgr"].id
    dates = {
        "open": date(2024, 1, 10),
        "closed_2024": date(2024, 2, 10),
        "deleted": date(2025, 3, 10),
        "is_closed_false": date(2025, 4, 10),
        "closed_2026": date(2026, 7, 10),
    }
    adjs = [
        _make_daily_excess(adj_id=idx, target_date=d)
        for idx, d in enumerate(dates.values(), start=1)
    ]
    async_db_session.add_all(adjs)
    async_db_session.add_all([
        PayrollClosure(year=2024, month=2, is_closed=True, closed_by_user_id=mgr_id),
        PayrollClosure(
            year=2025,
            month=3,
            is_closed=True,
            closed_by_user_id=mgr_id,
            deleted_at=datetime(2025, 4, 1, 9, 0, tzinfo=timezone.utc),
        ),
        PayrollClosure(year=2025, month=4, is_closed=False, closed_by_user_id=mgr_id),
        PayrollClosure(year=2026, month=7, is_closed=True, closed_by_user_id=mgr_id),
    ])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    items = await service.get_all_enriched(limit=20)
    by_date = {r.target_date: AdjustmentRequestResponse.model_validate(r).metadata_info["periodo_fechado"] for r in items}

    assert by_date[dates["open"]] is False
    assert by_date[dates["closed_2024"]] is True
    assert by_date[dates["deleted"]] is False
    assert by_date[dates["is_closed_false"]] is False
    assert by_date[dates["closed_2026"]] is True


@pytest.mark.asyncio
async def test_daily_excess_legacy_resolution_and_no_db_writes(async_db_session, seeded_users):
    # 1. Columns NULL + valid structured DailySummary -> uses summary
    d1 = date(2026, 4, 1)
    adj1 = _make_daily_excess(
        adj_id=1,
        target_date=d1,
        amount_minutes=45,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Texto legado genérico",
    )
    sum1 = DailySummary(
        user_id=1,
        apuration_date=d1,
        worked_minutes=Decimal("525"),
        accounted_minutes=Decimal("480"),
        expected_minutes=Decimal("480"),
        excess_minutes=Decimal("45"),
        work_excess_minutes=Decimal("35"),
        early_return_minutes=Decimal("10"),
        authorized_excess_minutes=Decimal("0"),
        missing_minutes=Decimal("0"),
        waiver_minutes=Decimal("0"),
    )

    # 2. Columns NULL + DailySummary 0+0 (default) + text with 2 parts -> ignores 0+0, parses text
    d2 = date(2026, 4, 2)
    adj2 = _make_daily_excess(
        adj_id=2,
        target_date=d2,
        amount_minutes=40,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Excedente automático detectado: 25min de jornada excedente, 15min de almoço adiantado",
    )
    sum2 = DailySummary(
        user_id=1,
        apuration_date=d2,
        worked_minutes=Decimal("520"),
        accounted_minutes=Decimal("480"),
        expected_minutes=Decimal("480"),
        excess_minutes=Decimal("40"),
        work_excess_minutes=Decimal("0"),
        early_return_minutes=Decimal("0"),
        authorized_excess_minutes=Decimal("0"),
        missing_minutes=Decimal("0"),
        waiver_minutes=Decimal("0"),
    )

    # 3. Columns NULL + text only work
    d3 = date(2026, 4, 3)
    adj3 = _make_daily_excess(
        adj_id=3,
        target_date=d3,
        amount_minutes=20,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Excedente automático detectado: 20min de jornada excedente",
    )

    # 4. Columns NULL + text only early
    d4 = date(2026, 4, 4)
    adj4 = _make_daily_excess(
        adj_id=4,
        target_date=d4,
        amount_minutes=15,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Excedente automático detectado: 15min de almoço adiantado",
    )

    # 5. Columns NULL + ambiguous/invalid text -> None, None
    d5 = date(2026, 4, 5)
    adj5 = _make_daily_excess(
        adj_id=5,
        target_date=d5,
        amount_minutes=50,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Excedente automático detectado: 10min de jornada excedente, 10min de almoço adiantado",
    )

    # 6. Structured columns valid diverging from text -> prefers structured columns
    d6 = date(2026, 4, 6)
    adj6 = _make_daily_excess(
        adj_id=6,
        target_date=d6,
        amount_minutes=40,
        work_excess_minutes=28,
        early_return_minutes=12,
        reason_text="Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
    )

    async_db_session.add_all([adj1, sum1, adj2, sum2, adj3, adj4, adj5, adj6])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    with _count_queries(async_db_session) as queries:
        items = await service.get_all_enriched(limit=20)
        responses = {r.id: AdjustmentRequestResponse.model_validate(r) for r in items}

    assert not any(
        q.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        for q in queries
    )

    assert (
        responses[1].metadata_info["jornada_excedente_minutos"],
        responses[1].metadata_info["almoco_adiantado_minutos"],
    ) == (35, 10)
    assert (
        responses[2].metadata_info["jornada_excedente_minutos"],
        responses[2].metadata_info["almoco_adiantado_minutos"],
    ) == (25, 15)
    assert (
        responses[3].metadata_info["jornada_excedente_minutos"],
        responses[3].metadata_info["almoco_adiantado_minutos"],
    ) == (20, 0)
    assert (
        responses[4].metadata_info["jornada_excedente_minutos"],
        responses[4].metadata_info["almoco_adiantado_minutos"],
    ) == (0, 15)
    assert (
        responses[5].metadata_info["jornada_excedente_minutos"],
        responses[5].metadata_info["almoco_adiantado_minutos"],
    ) == (None, None)
    assert (
        responses[6].metadata_info["jornada_excedente_minutos"],
        responses[6].metadata_info["almoco_adiantado_minutos"],
    ) == (28, 12)

    # Confirm DB columns for legacy rows were NOT mutated
    persisted = (
        await async_db_session.scalars(
            select(AdjustmentRequest).where(AdjustmentRequest.id.in_([1, 2, 3, 4, 5]))
        )
    ).all()
    for row in persisted:
        assert row.work_excess_minutes is None
        assert row.early_return_minutes is None


def test_daily_excess_total_minutes_none_and_rounding_half_up():
    resp_none = AdjustmentRequestResponse(
        id=99,
        user_id=1,
        user_name="Colaborador",
        status=AdjustmentStatus.PENDING,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 5, 1),
        amount_hours=None,
        approved_amount_hours=None,
        reason_text="Sem total",
        created_at=datetime(2026, 5, 1, 18, 0, tzinfo=TZ),
    )
    assert resp_none.amount_minutes is None
    assert resp_none.approved_amount_minutes is None
    assert resp_none.metadata_info["jornada_excedente_minutos"] is None
    assert resp_none.metadata_info["almoco_adiantado_minutos"] is None
    assert resp_none.metadata_info["periodo_fechado"] is False

    # 0.075h == 4.5min (round=4 banker's, ROUND_HALF_UP=5); 0.175h == 10.5min (round=10, ROUND_HALF_UP=11)
    resp_half = AdjustmentRequestResponse(
        id=100,
        user_id=1,
        user_name="Colaborador",
        status=AdjustmentStatus.APPROVED,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 5, 1),
        amount_hours=0.075,
        approved_amount_hours=0.175,
        created_at=datetime(2026, 5, 1, 18, 0, tzinfo=TZ),
    )
    assert resp_half.amount_minutes == 5
    assert resp_half.approved_amount_minutes == 11


def test_response_and_openapi_schema_do_not_leak_internal_attributes():
    resp = AdjustmentRequestResponse(
        id=1,
        user_id=1,
        user_name="Colaborador",
        status=AdjustmentStatus.PENDING,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 5, 1),
        amount_hours=40 / 60,
        work_excess_minutes=30,
        early_return_minutes=10,
        _daily_excess_context={
            "worked_minutes": 520,
            "expected_minutes": 480,
            "period_closed": True,
        },
        created_at=datetime(2026, 5, 1, 18, 0, tzinfo=TZ),
    )
    dumped = resp.model_dump()
    dumped_json = resp.model_dump_json()
    schema = AdjustmentRequestResponse.model_json_schema()
    schema_props = set(schema.get("properties", {}).keys())

    for forbidden in (
        "_daily_excess_context",
        "work_excess_minutes",
        "early_return_minutes",
        "_work_excess_minutes",
        "_early_return_minutes",
    ):
        assert forbidden not in dumped
        assert forbidden not in dumped_json
        assert forbidden not in schema_props

    assert dumped["metadata_info"]["jornada_excedente_minutos"] == 30
    assert dumped["metadata_info"]["almoco_adiantado_minutos"] == 10
    assert dumped["metadata_info"]["trabalhado_minutos"] == 520
    assert dumped["metadata_info"]["expediente_previsto_minutos"] == 480
    assert dumped["metadata_info"]["periodo_fechado"] is True


@pytest.mark.asyncio
async def test_enrich_query_counts_empty_non_excess_and_constant_for_daily_excess(async_db_session, seeded_users):
    service = AdjustmentService(db=async_db_session)

    # 1. Empty page: 0 queries
    with _count_queries(async_db_session) as q_empty:
        res_empty = await service._enrich_adjustments_with_records(async_db_session, [])
    assert res_empty == []
    assert len(q_empty) == 0

    # 2. Non-DAILY_EXCESS page (WAIVER + FORGOT_PUNCH): 2 queries (time_records + user_work_schedule_configs)
    waiver = AdjustmentRequest(
        id=200,
        user_id=1,
        adjustment_type=AdjustmentType.WAIVER,
        target_date=date(2026, 5, 1),
        amount_minutes=120,
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 5, 1, 10, 0, tzinfo=TZ),
    )
    forgot = AdjustmentRequest(
        id=201,
        user_id=1,
        adjustment_type=AdjustmentType.FORGOT_PUNCH,
        target_date=date(2026, 5, 2),
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 5, 2, 10, 0, tzinfo=TZ),
    )
    async_db_session.add_all([waiver, forgot])
    await async_db_session.commit()

    with _count_queries(async_db_session) as q_non_excess:
        await service._enrich_adjustments_with_records(async_db_session, [waiver, forgot])
    assert len(q_non_excess) == 2
    joined_non_excess = "\n".join(q_non_excess).lower()
    assert "time_records" in joined_non_excess
    assert "user_work_schedule_configs" in joined_non_excess
    assert "daily_summaries" not in joined_non_excess
    assert "payroll_closures" not in joined_non_excess

    # 3. 1 DAILY_EXCESS vs 50 DAILY_EXCESS across sparse years (2024 and 2026) with 2025 records in between
    single_adj = _make_daily_excess(adj_id=300, user_id=1, target_date=date(2024, 1, 1))
    many_adjs = [
        _make_daily_excess(
            adj_id=400 + i,
            user_id=1 if i % 2 == 0 else 2,
            target_date=date(2024, 1, (i % 25) + 1) if i < 25 else date(2026, 12, (i % 25) + 1),
        )
        for i in range(50)
    ]
    # Add time records: one valid in 2024, one ignored in 2024, one deleted in 2024, one in 2025 (intermediate year)
    rec_valid = TimeRecord(
        user_id=1,
        record_type=RecordType.ENTRY,
        record_datetime=datetime(2024, 1, 1, 8, 0, tzinfo=TZ),
        is_ignored=False,
    )
    rec_ignored = TimeRecord(
        user_id=1,
        record_type=RecordType.ENTRY,
        record_datetime=datetime(2024, 1, 1, 9, 0, tzinfo=TZ),
        is_ignored=True,
    )
    rec_deleted = TimeRecord(
        user_id=1,
        record_type=RecordType.EXIT,
        record_datetime=datetime(2024, 1, 1, 12, 0, tzinfo=TZ),
        is_ignored=False,
        deleted_at=datetime(2024, 1, 2, 10, 0, tzinfo=TZ),
    )
    rec_2025 = TimeRecord(
        user_id=1,
        record_type=RecordType.ENTRY,
        record_datetime=datetime(2025, 6, 15, 8, 0, tzinfo=TZ),
        is_ignored=False,
    )
    async_db_session.add_all([single_adj, *many_adjs, rec_valid, rec_ignored, rec_deleted, rec_2025])
    await async_db_session.commit()

    # Check 1 DAILY_EXCESS -> 4 queries (time_records + schedules + daily_summaries + payroll_closures)
    with _count_queries(async_db_session) as q_one:
        await service._enrich_adjustments_with_records(async_db_session, [single_adj])
    assert len(q_one) == 4

    # Check 50 DAILY_EXCESS -> still exactly 4 queries, and intermediate 2025 record not fetched
    with _count_queries(async_db_session) as q_fifty:
        enriched_fifty = await service._enrich_adjustments_with_records(async_db_session, many_adjs)
    assert len(q_fifty) == 4
    joined = "\n".join(q_fifty).lower()
    assert "time_records" in joined
    assert "user_work_schedule_configs" in joined
    assert "daily_summaries" in joined
    assert "payroll_closures" in joined

    # Check only valid 2024-01-01 record attached (ignored/deleted excluded)
    adj_2024_01_01 = next(a for a in enriched_fifty if a.user_id == 1 and a.target_date == date(2024, 1, 1))
    assert [r.id for r in adj_2024_01_01.time_records] == [rec_valid.id]
    # Confirm query does NOT use a broad range spanning 2025 (2025-06-15 must not match)
    assert all(
        r.record_datetime.year != 2025
        for a in enriched_fifty
        for r in a.time_records
    )
    # Confirm time_records SQL explicitly filters each date boundary rather than single 2024->2026 range
    assert "2025" not in q_fifty[0]
    assert q_fifty[0].lower().count("record_datetime >=") > 2


@pytest.mark.asyncio
async def test_enrich_gives_independent_time_records_lists_for_same_user_and_date(
    async_db_session, seeded_users
):
    target = date(2026, 8, 10)
    adj1 = _make_daily_excess(adj_id=500, user_id=1, target_date=target)
    adj2 = _make_daily_excess(adj_id=501, user_id=1, target_date=target)
    rec = TimeRecord(
        user_id=1,
        record_type=RecordType.ENTRY,
        record_datetime=datetime(2026, 8, 10, 8, 0, tzinfo=TZ),
        is_ignored=False,
    )
    async_db_session.add_all([adj1, adj2, rec])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    enriched = await service._enrich_adjustments_with_records(async_db_session, [adj1, adj2])

    assert [r.id for r in enriched[0].time_records] == [rec.id]
    assert [r.id for r in enriched[1].time_records] == [rec.id]
    assert enriched[0].time_records is not enriched[1].time_records
    enriched[0].time_records.clear()
    assert [r.id for r in enriched[1].time_records] == [rec.id]
