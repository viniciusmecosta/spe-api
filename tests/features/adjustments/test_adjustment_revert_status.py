from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.exceptions import DomainException
from app.features.adjustments.adjustment_exceptions import ExcessApprovalLimitError
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.payroll.payroll_models import PayrollClosure
from app.features.system.system_models import AuditLog
from app.features.users.user_models import User
from app.main import app
from app.shared import deps
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType, UserRole


@pytest_asyncio.fixture
async def seeded_users(async_db_session):
    emp = User(
        id=1,
        username="emp_revert",
        name="Colaborador Revert",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    mgr = User(
        id=2,
        username="mgr_revert",
        name="Gestor Anterior",
        password_hash="x",
        role=UserRole.MANAGER,
        is_active=True,
    )
    maint = User(
        id=3,
        username="maint_revert",
        name="Admin Mantenedor",
        password_hash="x",
        role=UserRole.MAINTAINER,
        is_active=True,
    )
    async_db_session.add_all([emp, mgr, maint])
    await async_db_session.commit()
    return {"emp": emp, "mgr": mgr, "maint": maint}


async def _seed_adjustment(
    session,
    *,
    user_id: int = 1,
    adjustment_type: AdjustmentType = AdjustmentType.DAILY_EXCESS,
    status: AdjustmentStatus = AdjustmentStatus.PENDING,
    amount_minutes: int | None = 40,
    approved_amount_minutes: int | None = None,
    manager_id: int | None = None,
    target_date: date = date(2026, 8, 14),
    record_type: RecordType | None = None,
    punch_time: time | None = None,
) -> AdjustmentRequest:
    adj = AdjustmentRequest(
        user_id=user_id,
        adjustment_type=adjustment_type,
        record_type=record_type,
        target_date=target_date,
        time=punch_time,
        amount_minutes=amount_minutes,
        approved_amount_minutes=approved_amount_minutes,
        reason_text="Motivo teste",
        status=status,
        manager_id=manager_id,
        created_at=datetime(2026, 8, 14, 10, 0, tzinfo=timezone.utc),
    )
    session.add(adj)
    await session.commit()
    await session.refresh(adj)
    return adj


def _make_client(session, user: User) -> httpx.AsyncClient:
    app.dependency_overrides[deps.get_async_db] = lambda: session
    app.dependency_overrides[deps.get_current_active_user] = lambda: user
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


async def _get_revert_audits(session, entity_id: int) -> list[AuditLog]:
    rows = await session.scalars(
        select(AuditLog)
        .where(
            AuditLog.action == "REVERT_ADJUSTMENT",
            AuditLog.entity_id == entity_id,
        )
        .order_by(AuditLog.id.asc())
    )
    return list(rows.all())


async def _reload_adjustment(session, adj_id: int) -> AdjustmentRequest:
    session.expire_all()
    adj = await session.scalar(
        select(AdjustmentRequest).where(AdjustmentRequest.id == adj_id)
    )
    assert adj is not None
    return adj


@pytest.mark.asyncio
async def test_revert_daily_excess_approved_to_pending_clears_approved_minutes(
    async_db_session, seeded_users
):
    mgr_id = seeded_users["mgr"].id
    maint_id = seeded_users["maint"].id
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.APPROVED,
        amount_minutes=40,
        approved_amount_minutes=30,
        manager_id=mgr_id,
    )
    adj_id = adj.id
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj_id}/revert-status",
                json={"status": "PENDING", "comment": "Voltar para pendente"},
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "PENDING"
    assert body["approved_amount_minutes"] is None
    assert body["approved_amount_hours"] is None
    assert body["metadata_info"]["tempo_aprovado_minutos"] is None
    assert body["manager_name"] == "Admin Mantenedor"

    reloaded = await _reload_adjustment(async_db_session, adj_id)
    assert reloaded.status == AdjustmentStatus.PENDING
    assert reloaded.approved_amount_minutes is None
    assert reloaded.manager_id == maint_id

    audits = await _get_revert_audits(async_db_session, adj_id)
    assert len(audits) == 1
    assert audits[0].old_data["approved_amount_minutes"] == 30
    assert audits[0].new_data["approved_amount_minutes"] is None
    assert audits[0].old_data["status"] == "APPROVED"
    assert audits[0].new_data["status"] == "PENDING"
    assert audits[0].new_data["comment"] == "Voltar para pendente"


@pytest.mark.asyncio
async def test_revert_daily_excess_approved_to_rejected_sets_zero_minutes(
    async_db_session, seeded_users
):
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.APPROVED,
        amount_minutes=40,
        approved_amount_minutes=30,
        manager_id=seeded_users["mgr"].id,
    )
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj.id}/revert-status",
                json={"status": "REJECTED", "comment": "Rejeitar excedente"},
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "REJECTED"
    assert body["approved_amount_minutes"] == 0
    assert body["approved_amount_hours"] == 0.0
    assert body["metadata_info"]["tempo_aprovado_minutos"] == 0
    assert body["manager_name"] == "Admin Mantenedor"

    reloaded = await _reload_adjustment(async_db_session, adj.id)
    assert reloaded.status == AdjustmentStatus.REJECTED
    assert reloaded.approved_amount_minutes == 0

    audits = await _get_revert_audits(async_db_session, adj.id)
    assert len(audits) == 1
    assert audits[0].old_data["approved_amount_minutes"] == 30
    assert audits[0].new_data["approved_amount_minutes"] == 0
    assert audits[0].new_data["status"] == "REJECTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status,initial_approved", [
    (AdjustmentStatus.PENDING, None),
    (AdjustmentStatus.REJECTED, 0),
])
@pytest.mark.parametrize("payload_extra,expected_minutes", [
    ({}, 40),
    ({"approved_amount_minutes": None}, 40),
    ({"approved_amount_minutes": 0}, 0),
    ({"approved_amount_minutes": 30}, 30),
    ({"approved_amount_minutes": 40}, 40),
])
async def test_revert_daily_excess_to_approved_minutes_rules(
    async_db_session,
    seeded_users,
    initial_status,
    initial_approved,
    payload_extra,
    expected_minutes,
):
    adj = await _seed_adjustment(
        async_db_session,
        status=initial_status,
        amount_minutes=40,
        approved_amount_minutes=initial_approved,
        manager_id=seeded_users["mgr"].id,
    )
    payload: dict[str, Any] = {
        "status": "APPROVED",
        "comment": "Aprovar via reversão",
        **payload_extra,
    }
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj.id}/revert-status",
                json=payload,
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "APPROVED"
    assert body["approved_amount_minutes"] == expected_minutes
    assert body["approved_amount_hours"] == pytest.approx(
        float(Decimal(expected_minutes) / Decimal(60))
    )
    assert body["metadata_info"]["tempo_aprovado_minutos"] == expected_minutes
    assert body["manager_name"] == "Admin Mantenedor"

    reloaded = await _reload_adjustment(async_db_session, adj.id)
    assert reloaded.status == AdjustmentStatus.APPROVED
    assert reloaded.approved_amount_minutes == expected_minutes

    audits = await _get_revert_audits(async_db_session, adj.id)
    assert len(audits) == 1
    if initial_approved != expected_minutes:
        assert audits[0].old_data["approved_amount_minutes"] == initial_approved
        assert audits[0].new_data["approved_amount_minutes"] == expected_minutes
    assert audits[0].new_data["status"] == "APPROVED"


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_status,initial_approved", [
    (AdjustmentStatus.PENDING, None),
    (AdjustmentStatus.REJECTED, 0),
])
async def test_revert_daily_excess_above_limit_returns_400_and_rolls_back(
    async_db_session, seeded_users, initial_status, initial_approved
):
    mgr_id = seeded_users["mgr"].id
    adj = await _seed_adjustment(
        async_db_session,
        status=initial_status,
        amount_minutes=40,
        approved_amount_minutes=initial_approved,
        manager_id=mgr_id,
    )
    adj_id = adj.id
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj_id}/revert-status",
                json={
                    "status": "APPROVED",
                    "comment": "Acima do limite",
                    "approved_amount_minutes": 41,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 400
    assert resp.json()["detail"] == ExcessApprovalLimitError().detail

    reloaded = await _reload_adjustment(async_db_session, adj_id)
    assert reloaded.status == initial_status
    assert reloaded.approved_amount_minutes == initial_approved
    assert reloaded.manager_id == mgr_id

    audits = await _get_revert_audits(async_db_session, adj_id)
    assert audits == []


@pytest.mark.asyncio
async def test_revert_daily_excess_negative_minutes_returns_422_http_and_service(
    async_db_session, seeded_users
):
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.PENDING,
        amount_minutes=40,
        approved_amount_minutes=None,
    )
    adj_id = adj.id
    maint_id = seeded_users["maint"].id
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj_id}/revert-status",
                json={
                    "status": "APPROVED",
                    "comment": "Negativo",
                    "approved_amount_minutes": -1,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 422

    # Defense in depth directly in service
    service = AdjustmentService(db=async_db_session)
    with pytest.raises(DomainException) as exc_info:
        await service.revert_adjustment_status(
            db=async_db_session,
            request_id=adj_id,
            manager_id=maint_id,
            new_status=AdjustmentStatus.APPROVED,
            comment="Negativo direto",
            approved_amount_minutes=-1,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.detail == "O tempo aprovado não pode ser negativo."

    reloaded = await _reload_adjustment(async_db_session, adj_id)
    assert reloaded.status == AdjustmentStatus.PENDING
    assert reloaded.approved_amount_minutes is None
    assert await _get_revert_audits(async_db_session, adj_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("role_key", ["emp", "mgr"])
async def test_revert_status_forbidden_for_non_maintainer(
    async_db_session, seeded_users, role_key
):
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.APPROVED,
        amount_minutes=40,
        approved_amount_minutes=40,
    )
    try:
        async with _make_client(async_db_session, seeded_users[role_key]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj.id}/revert-status",
                json={
                    "status": "PENDING",
                    "comment": "Sem permissão",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 403

    reloaded = await _reload_adjustment(async_db_session, adj.id)
    assert reloaded.status == AdjustmentStatus.APPROVED
    assert reloaded.approved_amount_minutes == 40
    assert await _get_revert_audits(async_db_session, adj.id) == []


@pytest.mark.asyncio
async def test_revert_status_idempotent_same_status_does_not_mutate_or_audit(
    async_db_session, seeded_users
):
    mgr_id = seeded_users["mgr"].id
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.APPROVED,
        amount_minutes=40,
        approved_amount_minutes=25,
        manager_id=mgr_id,
    )
    adj_id = adj.id
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj_id}/revert-status",
                json={
                    "status": "APPROVED",
                    "comment": "Mesmo status",
                    "approved_amount_minutes": 40,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "APPROVED"
    assert body["approved_amount_minutes"] == 25
    assert body["manager_name"] == "Gestor Anterior"

    reloaded = await _reload_adjustment(async_db_session, adj_id)
    assert reloaded.approved_amount_minutes == 25
    assert reloaded.manager_id == mgr_id
    assert await _get_revert_audits(async_db_session, adj_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("adj_type,amount_minutes,record_type,punch_time", [
    (AdjustmentType.WAIVER, 120, None, None),
    (AdjustmentType.FORGOT_PUNCH, None, RecordType.ENTRY, time(8, 0)),
])
@pytest.mark.parametrize("target_status", [
    AdjustmentStatus.APPROVED,
    AdjustmentStatus.REJECTED,
    AdjustmentStatus.PENDING,
])
async def test_revert_status_other_types_not_affected_by_daily_excess_rules(
    async_db_session,
    seeded_users,
    adj_type,
    amount_minutes,
    record_type,
    punch_time,
    target_status,
):
    initial_status = (
        AdjustmentStatus.PENDING
        if target_status != AdjustmentStatus.PENDING
        else AdjustmentStatus.APPROVED
    )
    adj = await _seed_adjustment(
        async_db_session,
        adjustment_type=adj_type,
        status=initial_status,
        amount_minutes=amount_minutes,
        approved_amount_minutes=None,
        record_type=record_type,
        punch_time=punch_time,
        manager_id=seeded_users["mgr"].id,
    )
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj.id}/revert-status",
                json={
                    "status": target_status.value,
                    "comment": "Reversão outro tipo",
                    "approved_amount_minutes": 999,
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == target_status.value
    assert body["approved_amount_minutes"] is None

    reloaded = await _reload_adjustment(async_db_session, adj.id)
    assert reloaded.status == target_status
    assert reloaded.approved_amount_minutes is None


@pytest.mark.asyncio
async def test_revert_status_closed_payroll_period_returns_400_and_rolls_back(
    async_db_session, seeded_users
):
    mgr_id = seeded_users["mgr"].id
    maint_id = seeded_users["maint"].id
    closure = PayrollClosure(
        month=8,
        year=2026,
        is_closed=True,
        closed_by_user_id=maint_id,
    )
    async_db_session.add(closure)
    adj = await _seed_adjustment(
        async_db_session,
        status=AdjustmentStatus.APPROVED,
        amount_minutes=40,
        approved_amount_minutes=30,
        manager_id=mgr_id,
        target_date=date(2026, 8, 14),
    )
    adj_id = adj.id
    try:
        async with _make_client(async_db_session, seeded_users["maint"]) as client:
            resp = await client.put(
                f"/api/v1/adjustments/admin/{adj_id}/revert-status",
                json={
                    "status": "REJECTED",
                    "comment": "Folha fechada",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert resp.status_code == 400
    reloaded = await _reload_adjustment(async_db_session, adj_id)
    assert reloaded.status == AdjustmentStatus.APPROVED
    assert reloaded.approved_amount_minutes == 30
    assert reloaded.manager_id == mgr_id
    assert await _get_revert_audits(async_db_session, adj_id) == []


def test_revert_status_openapi_documents_400_and_approved_amount_minutes():
    schema = app.openapi()
    operation = schema["paths"]["/api/v1/adjustments/admin/{id}/revert-status"]["put"]
    assert "400" in operation["responses"]
    body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
    if "$ref" in body_schema:
        ref_name = body_schema["$ref"].split("/")[-1]
        body_schema = schema["components"]["schemas"][ref_name]
    assert "approved_amount_minutes" in body_schema["properties"]
