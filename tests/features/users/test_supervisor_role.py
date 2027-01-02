from datetime import date, datetime, time
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.features.adjustments.adjustment_exceptions import AdjustmentPermissionError
from app.features.adjustments.adjustment_repository import AsyncAdjustmentRepository
from app.features.adjustments.adjustment_schemas import (
    AdjustmentRequestCreate,
    AdjustmentReviewRequest,
)
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.auth.auth_service import AuthService
from app.features.reports.excel_service import ExcelService
from app.features.reports.report_exceptions import PendingAdjustmentsExistError
from app.features.reports.report_service import ReportService
from app.features.time_records.time_record_exceptions import ReceiptAccessDeniedError
from app.features.time_records.time_record_models import TimeRecord
from app.features.time_records.time_record_service import TimeRecordService
from app.features.users.user_authorization import UserAuthorizationPolicy
from app.features.users.user_exceptions import InsufficientPrivilegesError
from app.features.users.user_models import User
from app.features.users.user_repository import AsyncUserRepository
from app.main import app
from app.shared import deps
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType, UserRole
from app.shared.hashid_service import hashid_service


def _user(user_id: int, role: UserRole) -> User:
    return User(
        id=user_id,
        username=f"user_{user_id}",
        name=f"User {user_id}",
        role=role,
        is_active=True,
    )


def test_supervisor_deps_and_authorization():
    emp = _user(1, UserRole.EMPLOYEE)
    sup = _user(2, UserRole.SUPERVISOR)
    mgr = _user(3, UserRole.MANAGER)
    mnt = _user(4, UserRole.MAINTAINER)

    assert deps.get_current_supervisor(sup) is sup
    assert deps.get_current_supervisor(mgr) is mgr
    assert deps.get_current_supervisor(mnt) is mnt
    with pytest.raises(HTTPException) as exc:
        deps.get_current_supervisor(emp)
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc_mgr:
        deps.get_current_manager(sup)
    assert exc_mgr.value.status_code == 403

    UserAuthorizationPolicy.validate(mgr, requested_role=UserRole.SUPERVISOR)
    with pytest.raises(InsufficientPrivilegesError):
        UserAuthorizationPolicy.validate(sup, requested_role=UserRole.EMPLOYEE)


@pytest.mark.asyncio
async def test_supervisor_cannot_self_review_or_alter_decided_adjustment(async_db_session):
    emp = User(username="emp_sup", name="Emp", password_hash="h", role=UserRole.EMPLOYEE, is_active=True)
    sup = User(username="sup_user", name="Sup", password_hash="h", role=UserRole.SUPERVISOR, is_active=True)
    async_db_session.add_all([emp, sup])
    await async_db_session.commit()
    await async_db_session.refresh(emp)
    await async_db_session.refresh(sup)

    repo = AsyncAdjustmentRepository()
    service = AdjustmentService(db=async_db_session, repo=repo)

    # Team summary includes both EMPLOYEE and SUPERVISOR (hybrid profile)
    summary = await service.get_summary_by_user(db=async_db_session)
    summary_ids = {item.user_id for item in summary.employees}
    assert {emp.id, sup.id}.issubset(summary_ids)

    # Active employees repository includes SUPERVISOR
    active_users = await AsyncUserRepository().get_active_employees(async_db_session)
    assert {emp.id, sup.id}.issubset({u.id for u in active_users})

    # Supervisor can list team adjustments
    team_list = await service.list_adjustments(current_user=sup, scope="team")
    assert isinstance(team_list, list)

    # Create pending adjustments for employee and supervisor
    emp_adj = await repo.create(
        async_db_session,
        user_id=emp.id,
        obj_in=AdjustmentRequestCreate(
            adjustment_type=AdjustmentType.FORGOT_PUNCH,
            record_type=RecordType.ENTRY,
            target_date=date(2027, 1, 2),
            time=time(8, 0),
            reason_text="Ajuste colaborador",
        ),
    )
    sup_adj = await repo.create(
        async_db_session,
        user_id=sup.id,
        obj_in=AdjustmentRequestCreate(
            adjustment_type=AdjustmentType.FORGOT_PUNCH,
            record_type=RecordType.ENTRY,
            target_date=date(2027, 1, 2),
            time=time(8, 0),
            reason_text="Ajuste proprio supervisor",
        ),
    )

    emp_adj_id = emp_adj.id
    sup_adj_id = sup_adj.id
    sup_id = sup.id

    # Supervisor CANNOT judge own pending adjustment
    with pytest.raises(AdjustmentPermissionError, match="próprios ajustes"):
        await service.review_adjustment(
            request_id=sup_adj_id,
            manager_id=sup_id,
            review=AdjustmentReviewRequest(status=AdjustmentStatus.APPROVED, comment="auto"),
            reviewer_role=UserRole.SUPERVISOR,
        )

    # Supervisor CAN judge employee pending adjustment
    approved = await service.review_adjustment(
        request_id=emp_adj_id,
        manager_id=sup_id,
        review=AdjustmentReviewRequest(status=AdjustmentStatus.APPROVED, comment="ok"),
        reviewer_role=UserRole.SUPERVISOR,
    )
    assert approved.status == AdjustmentStatus.APPROVED

    # Supervisor CANNOT alter already decided adjustment (neither reject nor re-approve)
    with pytest.raises(AdjustmentPermissionError, match="alterar decisões"):
        await service.review_adjustment(
            request_id=emp_adj_id,
            manager_id=sup_id,
            review=AdjustmentReviewRequest(status=AdjustmentStatus.REJECTED, comment="mudar"),
            reviewer_role=UserRole.SUPERVISOR,
        )

    with pytest.raises(AdjustmentPermissionError, match="alterar decisões"):
        await service.review_adjustment(
            request_id=emp_adj_id,
            manager_id=sup_id,
            review=AdjustmentReviewRequest(status=AdjustmentStatus.APPROVED, comment="re-aprovar"),
            reviewer_role=UserRole.SUPERVISOR,
        )


@pytest.mark.asyncio
async def test_supervisor_report_and_receipt_permissions(async_db_mock):
    sup = _user(10, UserRole.SUPERVISOR)
    report_service = ReportService(db=async_db_mock)
    excel_service = ExcelService(db=async_db_mock)

    report_service.check_report_permission(sup)
    report_service.check_user_report_access(sup, user_id=99)
    excel_service._validate_employee_report_period(sup, month=1, year=2024)

    async_db_mock.scalar.return_value = False
    await report_service.validate_excel_export_permission(
        db=async_db_mock, current_user=sup, month=1, year=2026, now=datetime(2027, 1, 2)
    )

    async_db_mock.scalar.return_value = True
    with pytest.raises(PendingAdjustmentsExistError):
        await report_service.validate_excel_export_permission(
            db=async_db_mock, current_user=sup, month=1, year=2026, now=datetime(2027, 1, 2)
        )

    # Supervisor cannot read another user's punch receipt
    record = MagicMock(spec=TimeRecord)
    record.id = 77
    record.user_id = 99
    tr_repo = MagicMock()
    tr_repo.get = AsyncMock(return_value=record)
    tr_service = TimeRecordService(db=async_db_mock, repo=tr_repo)
    with pytest.raises(ReceiptAccessDeniedError):
        await tr_service._get_accessible_record(async_db_mock, hashid_service.encode(77), sup)


def test_supervisor_http_route_boundaries():
    sup = _user(20, UserRole.SUPERVISOR)
    app.dependency_overrides[deps.get_current_active_user] = lambda: sup
    try:
        with TestClient(app) as client:
            assert client.get("/api/v1/anomalies?month=1&year=2027").status_code == 403
            assert client.post("/api/v1/adjustments/admin/waive", json={}).status_code == 403
            assert client.delete("/api/v1/adjustments/1?reason=motivo+teste").status_code == 403
            assert client.put(
                "/api/v1/adjustments/admin/1/revert-status",
                json={"status": "PENDING", "comment": "reverter"},
            ).status_code == 403
            assert client.post("/api/v1/users/", json={}).status_code == 403
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_supervisor_dev_password_bypass(async_db_session, monkeypatch):
    sup = User(
        username="sup_dev_bypass",
        name="Sup Bypass",
        password_hash="not-matching-hash",
        role=UserRole.SUPERVISOR,
        is_active=True,
        password_change_required=False,
    )
    async_db_session.add(sup)
    await async_db_session.commit()

    monkeypatch.setattr("app.features.auth.auth_service.is_dev", lambda: True)
    token = await AuthService(async_db_session).authenticate("sup_dev_bypass", "qualquer-senha")
    assert token.access_token
