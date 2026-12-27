from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.core.config import settings
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_repository import AsyncAdjustmentRepository
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.users.user_models import User
from app.main import app
from app.shared import deps
from app.shared.enums import AdjustmentStatus, AdjustmentType, UserRole

TZ = ZoneInfo(settings.TIMEZONE)


def _adj(
    *,
    user_id: int,
    target_date: date,
    status: AdjustmentStatus = AdjustmentStatus.PENDING,
    adjustment_type: AdjustmentType = AdjustmentType.DAILY_EXCESS,
    deleted_at: datetime | None = None,
    created_at: datetime | None = None,
) -> AdjustmentRequest:
    return AdjustmentRequest(
        user_id=user_id,
        adjustment_type=adjustment_type,
        target_date=target_date,
        amount_minutes=60,
        reason_text="Teste",
        status=status,
        created_at=created_at or datetime(2026, 3, 1, 9, 0, tzinfo=TZ),
        deleted_at=deleted_at,
    )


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
async def summary_users(async_db_session):
    users = {
        "alice": User(id=1, username="alice", name="Alice", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        "bruno_1": User(id=2, username="bruno1", name="Bruno", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        "bruno_2": User(id=3, username="bruno2", name="Bruno", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        "carla": User(id=4, username="carla", name="Carla", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        "diana_inactive_pending": User(id=5, username="diana", name="Diana", password_hash="x", role=UserRole.EMPLOYEE, is_active=False),
        "edu_inactive_empty": User(id=6, username="edu", name="Edu", password_hash="x", role=UserRole.EMPLOYEE, is_active=False),
        "manager": User(id=7, username="mgr", name="Gestor", password_hash="x", role=UserRole.MANAGER, is_active=True),
        "maintainer": User(id=8, username="mnt", name="Mantenedor", password_hash="x", role=UserRole.MAINTAINER, is_active=True),
    }
    async_db_session.add_all(users.values())
    await async_db_session.flush()
    return users


@pytest.mark.asyncio
async def test_summary_empty_database(async_db_session):
    service = AdjustmentService(db=async_db_session)
    with _count_queries(async_db_session) as queries:
        summary = await service.get_summary_by_user()

    assert len(queries) == 1
    assert summary.total_pending == 0
    assert summary.total_history == 0
    assert summary.employees == []


@pytest.mark.asyncio
async def test_summary_includes_active_zero_excludes_managers_and_counts_single_query(async_db_session, summary_users):
    # Only manager/maintainer have requests; active employees have zero
    async_db_session.add_all([
        _adj(user_id=summary_users["manager"].id, target_date=date(2026, 3, 1), status=AdjustmentStatus.PENDING),
        _adj(user_id=summary_users["maintainer"].id, target_date=date(2026, 3, 2), status=AdjustmentStatus.APPROVED),
    ])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    with _count_queries(async_db_session) as queries:
        summary = await service.get_summary_by_user()

    assert len(queries) == 1
    assert summary.total_pending == 0
    assert summary.total_history == 0
    assert [e.user_id for e in summary.employees] == [1, 2, 3, 4]
    assert all(e.pending_count == 0 and e.history_count == 0 and e.oldest_pending_date is None for e in summary.employees)


@pytest.mark.asyncio
async def test_summary_ordering_ties_soft_deleted_and_multimonth_history(async_db_session, summary_users):
    async_db_session.add_all([
        # Alice: 2 pending (oldest 2026-03-05), 2 history across Jan and Feb
        _adj(user_id=1, target_date=date(2026, 3, 10), status=AdjustmentStatus.PENDING),
        _adj(user_id=1, target_date=date(2026, 3, 5), status=AdjustmentStatus.PENDING),
        _adj(user_id=1, target_date=date(2026, 1, 15), status=AdjustmentStatus.APPROVED),
        _adj(user_id=1, target_date=date(2026, 2, 20), status=AdjustmentStatus.REJECTED),
        # Soft-deleted for Alice must not count
        _adj(user_id=1, target_date=date(2026, 1, 1), status=AdjustmentStatus.PENDING, deleted_at=datetime(2026, 3, 2, tzinfo=TZ)),
        # Carla: 2 pending, older pending (2026-02-28) -> beats Alice on tie-break
        _adj(user_id=4, target_date=date(2026, 2, 28), status=AdjustmentStatus.PENDING),
        _adj(user_id=4, target_date=date(2026, 3, 20), status=AdjustmentStatus.PENDING),
        # Bruno 1 & Bruno 2: both 0 pending, same name -> tie-break by user_id ASC (NULLS LAST on oldest_pending_date)
        _adj(user_id=2, target_date=date(2025, 12, 1), status=AdjustmentStatus.APPROVED),
        _adj(user_id=3, target_date=date(2026, 3, 1), status=AdjustmentStatus.PENDING, deleted_at=datetime(2026, 3, 2, tzinfo=TZ)),
        # Inactive Diana: 1 pending WAIVER
        _adj(user_id=5, target_date=date(2026, 3, 12), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.WAIVER),
        # Inactive Edu: only soft-deleted -> should NOT appear by default
        _adj(user_id=6, target_date=date(2026, 3, 12), status=AdjustmentStatus.PENDING, deleted_at=datetime(2026, 3, 13, tzinfo=TZ)),
    ])
    await async_db_session.commit()

    repo = AsyncAdjustmentRepository()
    with _count_queries(async_db_session) as repo_queries:
        rows = await repo.get_summary_by_user(async_db_session)
    assert len(repo_queries) == 1
    assert [r["user_id"] for r in rows] == [4, 1, 5, 2, 3]

    service = AdjustmentService(db=async_db_session)
    with _count_queries(async_db_session) as svc_queries:
        summary = await service.get_summary_by_user()
    assert len(svc_queries) == 1

    assert summary.total_pending == 5
    assert summary.total_history == 3
    assert [(e.user_id, e.user_name, e.pending_count, e.history_count, e.oldest_pending_date) for e in summary.employees] == [
        (4, "Carla", 2, 0, date(2026, 2, 28)),
        (1, "Alice", 2, 2, date(2026, 3, 5)),
        (5, "Diana", 1, 0, date(2026, 3, 12)),
        (2, "Bruno", 0, 1, None),
        (3, "Bruno", 0, 0, None),
    ]


@pytest.mark.asyncio
async def test_summary_include_inactive_and_adjustment_type_filter(async_db_session, summary_users):
    async_db_session.add_all([
        _adj(user_id=1, target_date=date(2026, 3, 5), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.DAILY_EXCESS),
        _adj(user_id=5, target_date=date(2026, 3, 6), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.WAIVER),
    ])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)

    # Filter DAILY_EXCESS, include_inactive=False: Diana only has WAIVER pending -> excluded!
    filtered = await service.get_summary_by_user(adjustment_type=AdjustmentType.DAILY_EXCESS, include_inactive=False)
    assert [e.user_id for e in filtered.employees] == [1, 2, 3, 4]
    assert filtered.total_pending == 1
    assert filtered.total_history == 0

    # Filter FORGOT_PUNCH (no match): active users stay with 0, inactive excluded
    no_match = await service.get_summary_by_user(adjustment_type=AdjustmentType.FORGOT_PUNCH, include_inactive=False)
    assert [e.user_id for e in no_match.employees] == [1, 2, 3, 4]
    assert no_match.total_pending == 0
    assert no_match.total_history == 0

    # include_inactive=True includes both Diana and Edu with 0 for DAILY_EXCESS
    with_inactive = await service.get_summary_by_user(adjustment_type=AdjustmentType.DAILY_EXCESS, include_inactive=True)
    assert [e.user_id for e in with_inactive.employees] == [1, 2, 3, 4, 5, 6]
    assert with_inactive.total_pending == 1


@pytest.mark.asyncio
async def test_summary_handles_null_user_name(async_db_session):
    async_db_session.add(
        User(id=50, username="noname", name=None, password_hash="x", role=UserRole.EMPLOYEE, is_active=True)
    )
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    summary = await service.get_summary_by_user()
    assert len(summary.employees) == 1
    assert summary.employees[0].user_name == "Desconhecido"


@pytest.mark.asyncio
async def test_summary_orders_null_user_name_as_desconhecido_between_ana_and_zeca(async_db_session):
    async_db_session.add_all([
        User(id=51, username="zeca", name="Zeca", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        User(id=50, username="noname", name=None, password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
        User(id=52, username="ana", name="Ana", password_hash="x", role=UserRole.EMPLOYEE, is_active=True),
    ])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    summary = await service.get_summary_by_user()
    assert [e.user_name for e in summary.employees] == ["Ana", "Desconhecido", "Zeca"]


@pytest.mark.asyncio
async def test_summary_totals_reconcile_with_team_listing(async_db_session, summary_users):
    async_db_session.add_all([
        _adj(user_id=1, target_date=date(2026, 3, 5), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.DAILY_EXCESS),
        _adj(user_id=2, target_date=date(2026, 3, 6), status=AdjustmentStatus.APPROVED, adjustment_type=AdjustmentType.WAIVER),
        _adj(user_id=5, target_date=date(2026, 3, 7), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.WAIVER),
        _adj(user_id=5, target_date=date(2026, 3, 8), status=AdjustmentStatus.REJECTED, adjustment_type=AdjustmentType.DAILY_EXCESS),
        _adj(user_id=1, target_date=date(2026, 3, 9), status=AdjustmentStatus.PENDING, deleted_at=datetime(2026, 3, 10, tzinfo=TZ)),
    ])
    await async_db_session.commit()

    manager = summary_users["manager"]
    service = AdjustmentService(db=async_db_session)
    summary = await service.get_summary_by_user()
    team_pending = await service.list_adjustments(current_user=manager, scope="team", status="PENDING")
    team_history = await service.list_adjustments(current_user=manager, scope="team", status="NOT_PENDING")

    assert summary.total_pending == len(team_pending)
    assert summary.total_history == len(team_history)


@pytest_asyncio.fixture
async def summary_route_dataset(async_db_session, summary_users):
    async_db_session.add_all([
        _adj(user_id=1, target_date=date(2026, 3, 5), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.DAILY_EXCESS),
        _adj(user_id=5, target_date=date(2026, 3, 6), status=AdjustmentStatus.PENDING, adjustment_type=AdjustmentType.WAIVER),
    ])
    await async_db_session.commit()
    return summary_users


def test_summary_route_rbac_and_params(async_db_session, summary_route_dataset):
    users = summary_route_dataset

    async def override_db():
        yield async_db_session

    app.dependency_overrides[deps.get_async_db] = override_db
    try:
        # EMPLOYEE -> 403
        app.dependency_overrides[deps.get_current_active_user] = lambda: users["alice"]
        with TestClient(app) as client:
            assert client.get("/api/v1/adjustments/summary-by-user").status_code == 403

        # MANAGER -> 200
        app.dependency_overrides[deps.get_current_active_user] = lambda: users["manager"]
        with TestClient(app) as client:
            resp = client.get("/api/v1/adjustments/summary-by-user")
            assert resp.status_code == 200
            body = resp.json()
            assert body["total_pending"] == 2
            assert body["total_history"] == 0
            assert len(body["employees"]) == 5

            resp_filtered = client.get(
                "/api/v1/adjustments/summary-by-user",
                params={"adjustment_type": "DAILY_EXCESS", "include_inactive": "false"},
            )
            assert resp_filtered.status_code == 200
            assert resp_filtered.json()["total_pending"] == 1
            assert [e["user_id"] for e in resp_filtered.json()["employees"]] == [1, 2, 3, 4]

            # Invalid enum -> 422
            assert client.get("/api/v1/adjustments/summary-by-user", params={"adjustment_type": "NOPE"}).status_code == 422

        # MAINTAINER -> 200
        app.dependency_overrides[deps.get_current_active_user] = lambda: users["maintainer"]
        with TestClient(app) as client:
            resp = client.get("/api/v1/adjustments/summary-by-user", params={"include_inactive": "true"})
            assert resp.status_code == 200
            assert len(resp.json()["employees"]) == 6
    finally:
        app.dependency_overrides.clear()
