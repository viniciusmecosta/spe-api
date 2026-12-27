from datetime import date, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from app.core.config import settings
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_repository import AsyncAdjustmentRepository
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.users.user_models import User
from app.main import app
from app.shared import deps
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType, UserRole

TZ = ZoneInfo(settings.TIMEZONE)


def _make_adjustment(
    *,
    user_id: int,
    adjustment_type: AdjustmentType,
    target_date: date,
    status: AdjustmentStatus = AdjustmentStatus.PENDING,
    created_at: datetime | None = None,
    reviewed_at: datetime | None = None,
    deleted_at: datetime | None = None,
    amount_minutes: int | None = 60,
    record_type: RecordType | None = None,
    adj_time: time | None = None,
    reason_text: str | None = "Motivo teste",
) -> AdjustmentRequest:
    return AdjustmentRequest(
        user_id=user_id,
        adjustment_type=adjustment_type,
        record_type=record_type,
        target_date=target_date,
        time=adj_time,
        amount_minutes=amount_minutes,
        reason_text=reason_text,
        status=status,
        created_at=created_at or datetime(2026, 3, 1, 10, 0, tzinfo=TZ),
        reviewed_at=reviewed_at,
        deleted_at=deleted_at,
    )


@pytest_asyncio.fixture
async def filter_dataset(async_db_session):
    emp_a = User(
        id=101,
        username="emp_a",
        name="Alice",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    emp_b = User(
        id=102,
        username="emp_b",
        name="Bruno",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    manager = User(
        id=200,
        username="mgr",
        name="Gestor",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    async_db_session.add_all([emp_a, emp_b, manager])
    await async_db_session.flush()

    records = {
        "a_waiver_pending": _make_adjustment(
            user_id=101,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 10),
            status=AdjustmentStatus.PENDING,
            created_at=datetime(2026, 3, 10, 9, 0, tzinfo=TZ),
        ),
        "a_excess_pending": _make_adjustment(
            user_id=101,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 3, 12),
            status=AdjustmentStatus.PENDING,
            created_at=datetime(2026, 3, 12, 9, 0, tzinfo=TZ),
        ),
        "a_excess_approved": _make_adjustment(
            user_id=101,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 3, 5),
            status=AdjustmentStatus.APPROVED,
            created_at=datetime(2026, 3, 5, 9, 0, tzinfo=TZ),
            reviewed_at=datetime(2026, 3, 15, 11, 0, tzinfo=TZ),
        ),
        "a_forgot_rejected": _make_adjustment(
            user_id=101,
            adjustment_type=AdjustmentType.FORGOT_PUNCH,
            target_date=date(2026, 3, 20),
            status=AdjustmentStatus.REJECTED,
            record_type=RecordType.ENTRY,
            adj_time=time(8, 0),
            amount_minutes=None,
            created_at=datetime(2026, 3, 20, 9, 0, tzinfo=TZ),
            reviewed_at=datetime(2026, 3, 21, 14, 0, tzinfo=TZ),
        ),
        "a_deleted": _make_adjustment(
            user_id=101,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 3, 18),
            status=AdjustmentStatus.PENDING,
            deleted_at=datetime(2026, 3, 19, 8, 0, tzinfo=TZ),
        ),
        "b_waiver_pending": _make_adjustment(
            user_id=102,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 11),
            status=AdjustmentStatus.PENDING,
            created_at=datetime(2026, 3, 11, 9, 0, tzinfo=TZ),
        ),
        "b_excess_pending": _make_adjustment(
            user_id=102,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=date(2026, 3, 14),
            status=AdjustmentStatus.PENDING,
            created_at=datetime(2026, 3, 14, 9, 0, tzinfo=TZ),
        ),
    }
    async_db_session.add_all(records.values())
    await async_db_session.commit()
    return {
        "emp_a": emp_a,
        "emp_b": emp_b,
        "manager": manager,
        "records": records,
    }


@pytest.mark.asyncio
async def test_mine_ignores_foreign_user_id_and_hides_pending_daily_excess(async_db_session, filter_dataset):
    service = AdjustmentService(db=async_db_session)
    emp_a = filter_dataset["emp_a"]
    recs = filter_dataset["records"]

    results = await service.list_adjustments(
        current_user=emp_a,
        scope="mine",
        user_id=102,
    )
    ids = {r.id for r in results}
    assert ids == {
        recs["a_waiver_pending"].id,
        recs["a_excess_approved"].id,
        recs["a_forgot_rejected"].id,
    }
    assert recs["a_excess_pending"].id not in ids
    assert recs["b_waiver_pending"].id not in ids
    assert recs["b_excess_pending"].id not in ids


@pytest.mark.asyncio
async def test_mine_with_adjustment_type_daily_excess_still_hides_pending(async_db_session, filter_dataset):
    service = AdjustmentService(db=async_db_session)
    emp_a = filter_dataset["emp_a"]
    recs = filter_dataset["records"]

    results = await service.list_adjustments(
        current_user=emp_a,
        scope="mine",
        adjustment_type=AdjustmentType.DAILY_EXCESS,
    )
    assert [r.id for r in results] == [recs["a_excess_approved"].id]


@pytest.mark.asyncio
async def test_team_with_and_without_user_id_keeps_pending_daily_excess_visible(async_db_session, filter_dataset):
    service = AdjustmentService(db=async_db_session)
    manager = filter_dataset["manager"]
    recs = filter_dataset["records"]

    all_team = await service.list_adjustments(current_user=manager, scope="team")
    all_ids = {r.id for r in all_team}
    assert all_ids == {
        recs["a_waiver_pending"].id,
        recs["a_excess_pending"].id,
        recs["a_excess_approved"].id,
        recs["a_forgot_rejected"].id,
        recs["b_waiver_pending"].id,
        recs["b_excess_pending"].id,
    }
    assert recs["a_deleted"].id not in all_ids

    filtered_team = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
    )
    assert {r.id for r in filtered_team} == {
        recs["a_waiver_pending"].id,
        recs["a_excess_pending"].id,
        recs["a_excess_approved"].id,
        recs["a_forgot_rejected"].id,
    }


@pytest.mark.asyncio
async def test_team_combined_filters_and_ordering(async_db_session, filter_dataset):
    service = AdjustmentService(db=async_db_session)
    manager = filter_dataset["manager"]
    recs = filter_dataset["records"]

    pending_101 = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
        status="PENDING",
        order_by="target_date",
        order_direction="desc",
        limit=100,
    )
    assert [r.id for r in pending_101] == [
        recs["a_excess_pending"].id,
        recs["a_waiver_pending"].id,
    ]

    not_pending_101 = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
        status="NOT_PENDING",
        order_by="created_at",
        order_direction="desc",
    )
    # coalesce(reviewed_at, created_at): forgot_rejected (Mar 21) > excess_approved (Mar 15)
    assert [r.id for r in not_pending_101] == [
        recs["a_forgot_rejected"].id,
        recs["a_excess_approved"].id,
    ]

    daily_excess_101 = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        order_by="target_date",
        order_direction="asc",
    )
    assert [r.id for r in daily_excess_101] == [
        recs["a_excess_approved"].id,
        recs["a_excess_pending"].id,
    ]


@pytest.mark.asyncio
async def test_pagination_applies_after_filters(async_db_session, filter_dataset):
    service = AdjustmentService(db=async_db_session)
    manager = filter_dataset["manager"]
    recs = filter_dataset["records"]

    page_1 = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
        order_by="target_date",
        order_direction="asc",
        skip=0,
        limit=2,
    )
    page_2 = await service.list_adjustments(
        current_user=manager,
        scope="team",
        user_id=101,
        order_by="target_date",
        order_direction="asc",
        skip=2,
        limit=2,
    )
    assert [r.id for r in page_1] == [
        recs["a_excess_approved"].id,
        recs["a_waiver_pending"].id,
    ]
    assert [r.id for r in page_2] == [
        recs["a_excess_pending"].id,
        recs["a_forgot_rejected"].id,
    ]


@pytest.mark.asyncio
async def test_repository_preserves_positional_args_and_supports_new_kwargs(async_db_session, filter_dataset):
    repo = AsyncAdjustmentRepository()
    recs = filter_dataset["records"]

    all_rows = await repo.get_all(async_db_session, 0, 100, 3, 2026, "PENDING", "target_date", "asc")
    assert [r.id for r in all_rows] == [
        recs["a_waiver_pending"].id,
        recs["b_waiver_pending"].id,
        recs["a_excess_pending"].id,
        recs["b_excess_pending"].id,
    ]

    user_rows = await repo.get_all_by_user(
        async_db_session, 101, 0, 100, 3, 2026, None, "target_date", "asc",
        adjustment_type=AdjustmentType.DAILY_EXCESS,
    )
    assert [r.id for r in user_rows] == [recs["a_excess_approved"].id]


@pytest.mark.asyncio
async def test_service_get_all_enriched_and_get_my_enriched_forward_kwargs(mocker, async_db_mock):
    service = AdjustmentService()
    get_all = mocker.patch.object(service.repo, "get_all", new_callable=AsyncMock, return_value=[])
    get_by_user = mocker.patch.object(service.repo, "get_all_by_user", new_callable=AsyncMock, return_value=[])
    mocker.patch.object(service, "_enrich_adjustments_with_records", new_callable=AsyncMock, return_value=[])

    await service.get_all_enriched(
        async_db_mock, 1, 50, 3, 2026, "PENDING", "target_date", "desc",
        user_id=101, adjustment_type=AdjustmentType.DAILY_EXCESS,
    )
    get_all.assert_awaited_once_with(
        async_db_mock, 1, 50, 3, 2026, "PENDING", "target_date", "desc",
        target_user_id=101, adjustment_type=AdjustmentType.DAILY_EXCESS,
    )

    await service.get_my_enriched(
        async_db_mock, 101, 0, 20, 3, 2026, None, "created_at", "asc",
        adjustment_type=AdjustmentType.WAIVER,
    )
    get_by_user.assert_awaited_once_with(
        async_db_mock, 101, 0, 20, 3, 2026, None, "created_at", "asc",
        adjustment_type=AdjustmentType.WAIVER,
    )


def test_router_propagates_user_id_and_adjustment_type(async_db_session, filter_dataset):
    manager = filter_dataset["manager"]
    recs = filter_dataset["records"]

    async def override_db():
        yield async_db_session

    app.dependency_overrides[deps.get_current_active_user] = lambda: manager
    app.dependency_overrides[deps.get_async_db] = override_db
    try:
        with TestClient(app) as client:
            resp = client.get(
                "/api/v1/adjustments",
                params={
                    "scope": "team",
                    "user_id": 101,
                    "status": "PENDING",
                    "adjustment_type": "DAILY_EXCESS",
                    "order_by": "target_date",
                    "order_direction": "desc",
                    "limit": 100,
                },
            )
            assert resp.status_code == 200
            data = resp.json()
            assert [item["id"] for item in data] == [recs["a_excess_pending"].id]

            # Default behavior without new params
            resp_default = client.get("/api/v1/adjustments")
            assert resp_default.status_code == 200
            assert resp_default.json() == []
    finally:
        app.dependency_overrides.clear()


def test_router_mine_ignores_foreign_user_id_and_blocks_team_for_employee(async_db_session, filter_dataset):
    emp_a = filter_dataset["emp_a"]
    recs = filter_dataset["records"]

    async def override_db():
        yield async_db_session

    app.dependency_overrides[deps.get_current_active_user] = lambda: emp_a
    app.dependency_overrides[deps.get_async_db] = override_db
    try:
        with TestClient(app) as client:
            resp_mine = client.get("/api/v1/adjustments", params={"user_id": 102})
            assert resp_mine.status_code == 200
            ids = {item["id"] for item in resp_mine.json()}
            assert ids == {
                recs["a_waiver_pending"].id,
                recs["a_excess_approved"].id,
                recs["a_forgot_rejected"].id,
            }

            resp_team = client.get("/api/v1/adjustments", params={"scope": "team", "user_id": 101})
            assert resp_team.status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "params",
    [
        {"user_id": 0},
        {"user_id": -5},
        {"adjustment_type": "INVALID_TYPE"},
    ],
)
def test_router_validates_new_filter_params(params):
    user = SimpleNamespace(id=1, role=UserRole.MANAGER)
    app.dependency_overrides[deps.get_current_active_user] = lambda: user
    try:
        with TestClient(app) as client:
            resp = client.get("/api/v1/adjustments", params=params)
            assert resp.status_code == 422
    finally:
        app.dependency_overrides.clear()
