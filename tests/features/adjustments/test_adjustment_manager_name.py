from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import event

from app.core.config import settings
from app.database.unit_of_work import unit_of_work
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_repository import AsyncAdjustmentRepository
from app.features.adjustments.adjustment_schemas import (
    AdjustmentRequestCreate,
    AdjustmentRequestResponse,
    AdjustmentWaiverCreate,
)
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.users.user_models import User
from app.main import app  # noqa: F401 - garante registro de todos os modelos no metadata
from app.shared.enums import AdjustmentStatus, AdjustmentType, UserRole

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
    mgr1 = User(
        id=2,
        username="mgr1",
        name="Gestor Um",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    mgr2 = User(
        id=3,
        username="mgr2",
        name="Gestor Dois",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    mgr3 = User(
        id=4,
        username="mgr3",
        name="Gestor Tres",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    async_db_session.add_all([emp, mgr1, mgr2, mgr3])
    await async_db_session.commit()
    return {"emp": emp, "mgr1": mgr1, "mgr2": mgr2, "mgr3": mgr3}


def test_adjustment_model_manager_name_property():
    adj_without_manager = AdjustmentRequest(user=None, manager=None)
    assert adj_without_manager.manager_name is None

    adj_with_manager = AdjustmentRequest(user=None, manager=User(name="Gestor Um"))
    assert adj_with_manager.manager_name == "Gestor Um"

    adj_with_unnamed_manager = AdjustmentRequest(user=None, manager=User(name=None))
    assert adj_with_unnamed_manager.manager_name is None


def test_adjustment_model_composition_columns_nullable():
    table = AdjustmentRequest.__table__
    assert "work_excess_minutes" in table.c
    assert "early_return_minutes" in table.c
    assert table.c["work_excess_minutes"].nullable is True
    assert table.c["early_return_minutes"].nullable is True

    adj = AdjustmentRequest(
        user_id=1,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 3, 10),
        amount_minutes=45,
        work_excess_minutes=30,
        early_return_minutes=15,
    )
    assert adj.work_excess_minutes == 30
    assert adj.early_return_minutes == 15


@pytest.mark.asyncio
async def test_adjustment_without_manager_returns_none(async_db_session, seeded_users):
    repo = AsyncAdjustmentRepository()
    emp = seeded_users["emp"]

    created = await repo.create(
        async_db_session,
        user_id=emp.id,
        obj_in=AdjustmentRequestCreate(
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 10),
            amount_hours=1.0,
            reason_text="Consulta",
        ),
    )

    assert created.manager_id is None
    assert created.manager_name is None

    response = AdjustmentRequestResponse.model_validate(created)
    assert response.manager_id is None
    assert response.manager_name is None


@pytest.mark.asyncio
async def test_adjustment_reviewed_and_reassigned_same_session(async_db_session, seeded_users):
    repo = AsyncAdjustmentRepository()
    emp = seeded_users["emp"]
    mgr1 = seeded_users["mgr1"]
    mgr2 = seeded_users["mgr2"]

    created = await repo.create(
        async_db_session,
        user_id=emp.id,
        obj_in=AdjustmentRequestCreate(
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 11),
            amount_hours=2.0,
            reason_text="Exame",
        ),
    )
    assert created.manager_name is None

    # Primeira revisão por Gestor Um
    reviewed = await repo.update_status(
        async_db_session,
        created,
        AdjustmentStatus.APPROVED,
        manager_id=mgr1.id,
        comment="Aprovado pelo gestor 1",
    )
    assert reviewed.manager_id == mgr1.id
    assert reviewed.manager_name == "Gestor Um"
    resp1 = AdjustmentRequestResponse.model_validate(reviewed)
    assert resp1.manager_id == mgr1.id
    assert resp1.manager_name == "Gestor Um"

    # Troca de responsável na mesma sessão (expire_on_commit=False)
    reassigned = await repo.update_status(
        async_db_session,
        reviewed,
        AdjustmentStatus.REJECTED,
        manager_id=mgr2.id,
        comment="Revisado e rejeitado pelo gestor 2",
    )
    assert reassigned.manager_id == mgr2.id
    assert reassigned.manager_name == "Gestor Dois"
    resp2 = AdjustmentRequestResponse.model_validate(reassigned)
    assert resp2.manager_id == mgr2.id
    assert resp2.manager_name == "Gestor Dois"


@pytest.mark.asyncio
async def test_adjustment_reassigned_inside_unit_of_work_flush(async_db_session, seeded_users):
    repo = AsyncAdjustmentRepository()
    emp = seeded_users["emp"]
    mgr1 = seeded_users["mgr1"]
    mgr2 = seeded_users["mgr2"]

    async with unit_of_work(async_db_session):
        created = await repo.create(
            async_db_session,
            user_id=emp.id,
            obj_in=AdjustmentRequestCreate(
                adjustment_type=AdjustmentType.WAIVER,
                target_date=date(2026, 3, 13),
                amount_hours=1.0,
                reason_text="Reatribuição em flush",
            ),
        )
        assert created.manager_name is None

        reviewed = await repo.update_status(
            async_db_session,
            created,
            AdjustmentStatus.APPROVED,
            manager_id=mgr1.id,
            comment="Aprovado",
        )
        assert reviewed.manager_id == mgr1.id
        assert reviewed.manager_name == "Gestor Um"

        reassigned = await repo.update_status(
            async_db_session,
            reviewed,
            AdjustmentStatus.REJECTED,
            manager_id=mgr2.id,
            comment="Rejeitado por outro gestor",
        )
        assert reassigned.manager_id == mgr2.id
        assert reassigned.manager_name == "Gestor Dois"
        resp = AdjustmentRequestResponse.model_validate(reassigned)
        assert resp.manager_id == mgr2.id
        assert resp.manager_name == "Gestor Dois"


@pytest.mark.asyncio
async def test_create_manager_waiver_populates_manager_name(async_db_session, seeded_users):
    service = AdjustmentService(db=async_db_session)
    emp = seeded_users["emp"]
    mgr1 = seeded_users["mgr1"]

    response = await service.create_manager_waiver(
        waiver_in=AdjustmentWaiverCreate(
            user_id=emp.id,
            target_date=date(2026, 3, 12),
            amount_hours=1.5,
            reason_text="Abono manual",
        ),
        manager_id=mgr1.id,
    )

    assert response.manager_id == mgr1.id
    assert response.manager_name == "Gestor Um"


@pytest.mark.asyncio
async def test_list_adjustments_loads_manager_via_selectinload_without_n_plus_one(
    async_db_session, seeded_users
):
    repo = AsyncAdjustmentRepository()
    emp = seeded_users["emp"]
    mgr1 = seeded_users["mgr1"]
    mgr2 = seeded_users["mgr2"]
    mgr3 = seeded_users["mgr3"]

    # 6 ajustes: 3 com gestores distintos, 3 sem gestor
    now = datetime(2026, 3, 15, 10, 0, tzinfo=TZ)
    rows = [
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 1),
            amount_minutes=60,
            reason_text="Sem gestor 1",
            status=AdjustmentStatus.PENDING,
            created_at=now,
        ),
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 2),
            amount_minutes=60,
            reason_text="Com gestor 1",
            status=AdjustmentStatus.APPROVED,
            manager_id=mgr1.id,
            created_at=now,
            reviewed_at=now,
        ),
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 3),
            amount_minutes=60,
            reason_text="Com gestor 2",
            status=AdjustmentStatus.APPROVED,
            manager_id=mgr2.id,
            created_at=now,
            reviewed_at=now,
        ),
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 4),
            amount_minutes=60,
            reason_text="Com gestor 3",
            status=AdjustmentStatus.REJECTED,
            manager_id=mgr3.id,
            created_at=now,
            reviewed_at=now,
        ),
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 5),
            amount_minutes=60,
            reason_text="Sem gestor 2",
            status=AdjustmentStatus.PENDING,
            created_at=now,
        ),
        AdjustmentRequest(
            user_id=emp.id,
            adjustment_type=AdjustmentType.WAIVER,
            target_date=date(2026, 3, 6),
            amount_minutes=60,
            reason_text="Sem gestor 3",
            status=AdjustmentStatus.PENDING,
            created_at=now,
        ),
    ]
    async_db_session.add_all(rows)
    await async_db_session.commit()
    async_db_session.expunge_all()

    # get_all: 1 query principal + 3 selectinload (user, manager, attachments) = 4 queries fixas
    with _count_queries(async_db_session) as queries_all:
        items_all = await repo.get_all(async_db_session)
        responses_all = [AdjustmentRequestResponse.model_validate(item) for item in items_all]

    assert len(items_all) == 6
    assert len(queries_all) == 4
    users_queries_all = [q for q in queries_all if "FROM users" in q]
    assert len(users_queries_all) == 2  # 1 selectinload(user) + 1 selectinload(manager)
    assert sorted(r.manager_name or "" for r in responses_all) == [
        "",
        "",
        "",
        "Gestor Dois",
        "Gestor Tres",
        "Gestor Um",
    ]

    async_db_session.expunge_all()

    # get_all_by_user: mesma contagem fixa (4 queries, sem N+1)
    with _count_queries(async_db_session) as queries_user:
        items_user = await repo.get_all_by_user(async_db_session, user_id=emp.id)
        responses_user = [AdjustmentRequestResponse.model_validate(item) for item in items_user]

    assert len(items_user) == 6
    assert len(queries_user) == 4
    users_queries_user = [q for q in queries_user if "FROM users" in q]
    assert len(users_queries_user) == 2
    assert sorted(r.manager_name or "" for r in responses_user) == [
        "",
        "",
        "",
        "Gestor Dois",
        "Gestor Tres",
        "Gestor Um",
    ]
