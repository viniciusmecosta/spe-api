from datetime import date, datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, mock_open, patch
from zoneinfo import ZoneInfo

from fastapi import BackgroundTasks, status
from sqlalchemy.exc import IntegrityError

import pytest
from app.features.payroll.payroll_exceptions import (
    PayrollAlreadyClosedError,
    PayrollClosureNotFoundError,
    PayrollInvalidPeriodError,
    PayrollNotClosedError,
    PayrollPeriodClosedError,
    PayrollPermissionError,
    PayrollReportGenerationError,
)
from app.features.payroll.payroll_models import PayrollClosure
from app.features.payroll.payroll_service import payroll_service
from app.features.users.user_models import User
from app.shared.enums import UserRole


@pytest.fixture(autouse=True)
def mock_payroll_queue(mocker):
    mocker.patch('app.features.payroll.payroll_service.async_adjustment_repository.has_pending_in_month',
                 new_callable=AsyncMock, return_value=False)
    return mocker.patch('app.features.payroll.payroll_service.enqueue', new_callable=AsyncMock)



@pytest.fixture
def mock_background_tasks():
    return MagicMock(spec=BackgroundTasks)


@pytest.fixture
def mock_user_manager():
    user = MagicMock(spec=User)
    user.id = 1
    user.name = "Manager"
    user.role = UserRole.MANAGER
    return user


@pytest.fixture
def mock_user_maintainer():
    user = MagicMock(spec=User)
    user.id = 2
    user.name = "Maintainer"
    user.role = UserRole.MAINTAINER
    return user


@pytest.fixture
def mock_user_employee():
    user = MagicMock(spec=User)
    user.id = 3
    user.name = "Employee"
    user.role = UserRole.EMPLOYEE
    return user


def test_build_history():
    closure1 = MagicMock()
    closure1.id = 101
    closure1.closed_at = datetime(2023, 1, 10)
    closure1.closed_by_user_id = 1
    closure1.closed_by.name = "Manager"
    closure1.deleted_at = None

    closure2 = MagicMock()
    closure2.id = 102
    closure2.closed_at = datetime(2023, 1, 5)
    closure2.closed_by_user_id = 2
    closure2.closed_by.name = "Maintainer"
    closure2.deleted_at = datetime(2023, 1, 8)
    closure2.deleted_by = 2
    closure2.deleter.name = "Maintainer"
    closure2.reopen_observation = "Mistake"

    closures = [closure1, closure2]
    history = payroll_service._build_history(closures)

    assert len(history) == 3
    assert history[0]["id"] == 101
    assert history[0]["action"] == "Fechamento"
    assert history[0]["timestamp"] == datetime(2023, 1, 10)

    assert history[1]["id"] is None
    assert history[1]["action"] == "Reabertura"
    assert history[1]["timestamp"] == datetime(2023, 1, 8)

    assert history[2]["id"] == 102
    assert history[2]["action"] == "Fechamento"
    assert history[2]["timestamp"] == datetime(2023, 1, 5)


def test_build_history_no_names():
    closure1 = MagicMock()
    closure1.closed_at = datetime(2023, 1, 10)
    closure1.closed_by_user_id = 1
    closure1.closed_by = None
    closure1.deleted_at = datetime(2023, 1, 12)
    closure1.deleted_by = 1
    closure1.deleter = None
    closure1.reopen_observation = "Test"

    closures = [closure1]
    history = payroll_service._build_history(closures)

    assert len(history) == 2
    assert history[0]["user_name"] is None
    assert history[1]["user_name"] is None


def test_build_period_response_no_closure():
    response = payroll_service._build_period_response(1, 2023, {})
    assert response["month"] == 1
    assert response["year"] == 2023
    assert response["is_closed"] is False
    assert response["id"] is None
    assert response["closed_at"] is None
    assert response["closed_by_user_id"] is None
    assert response["closed_by_name"] is None
    assert response["history"] == []


def test_build_period_response_with_closure():
    closure = MagicMock()
    closure.id = 10
    closure.closed_at = datetime(2023, 1, 10)
    closure.closed_by_user_id = 1
    closure.closed_by.name = "Manager"
    closure.deleted_at = None

    closures_by_month = {1: [closure]}
    response = payroll_service._build_period_response(1, 2023, closures_by_month)

    assert response["month"] == 1
    assert response["year"] == 2023
    assert response["is_closed"] is True
    assert response["id"] == 10
    assert response["closed_at"] == datetime(2023, 1, 10)
    assert response["closed_by_user_id"] == 1
    assert response["closed_by_name"] == "Manager"
    assert len(response["history"]) == 1


def test_build_period_response_with_closure_no_name():
    closure = MagicMock()
    closure.id = 10
    closure.closed_at = datetime(2023, 1, 10)
    closure.closed_by_user_id = 1
    closure.closed_by = None
    closure.deleted_at = None

    closures_by_month = {1: [closure]}
    response = payroll_service._build_period_response(1, 2023, closures_by_month)

    assert response["closed_by_name"] is None


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_list_periods_past_year(mock_datetime, async_db_mock):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []
    async_db_mock.scalars.return_value = mock_scalars

    result = await payroll_service.list_periods(async_db_mock, 2023)
    assert len(result) == 12
    assert result[0]["month"] == 12
    assert result[-1]["month"] == 1


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_list_periods_current_year(mock_datetime, async_db_mock):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    closure = MagicMock(spec=PayrollClosure)
    closure.month = 2
    closure.year = 2024
    closure.id = 1
    closure.deleted_at = None
    closure.closed_by = None

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [closure]
    async_db_mock.scalars.return_value = mock_scalars

    result = await payroll_service.list_periods(async_db_mock, 2024)
    assert len(result) == 5
    assert result[0]["month"] == 5
    assert result[-1]["month"] == 1
    assert result[3]["is_closed"] is True
    assert result[3]["month"] == 2


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_list_periods_future_year(mock_datetime, async_db_mock):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = []
    async_db_mock.scalars.return_value = mock_scalars

    result = await payroll_service.list_periods(async_db_mock, 2025)
    assert len(result) == 0


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_list_periods_multiple_closures(mock_datetime, async_db_mock):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    closure1 = MagicMock(spec=PayrollClosure)
    closure1.month = 2
    closure1.year = 2024
    closure1.id = 1
    closure1.closed_at = datetime(2024, 2, 28)
    closure1.deleted_at = datetime(2024, 3, 1)
    closure1.closed_by = None
    closure1.deleter = None
    closure2 = MagicMock(spec=PayrollClosure)
    closure2.month = 2
    closure2.year = 2024
    closure2.id = 2
    closure2.closed_at = datetime(2024, 3, 2)
    closure2.deleted_at = None
    closure2.closed_by = None

    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [closure1, closure2]
    async_db_mock.scalars.return_value = mock_scalars

    result = await payroll_service.list_periods(async_db_mock, 2024)
    assert len(result) == 5
    month_2 = next(r for r in result if r["month"] == 2)
    assert month_2["is_closed"] is True
    assert month_2["id"] == 2
    assert len(month_2["history"]) == 3


@pytest.mark.asyncio
async def test_close_period_forbidden(async_db_mock, mock_user_employee, mock_background_tasks):
    with pytest.raises(PayrollPermissionError) as exc:
        await payroll_service.close_period(async_db_mock, 1, 2024, mock_user_employee, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_403_FORBIDDEN


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_close_period_current_month(mock_datetime, async_db_mock, mock_user_manager, mock_background_tasks):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    with pytest.raises(PayrollInvalidPeriodError) as exc:
        await payroll_service.close_period(async_db_mock, 5, 2024, mock_user_manager, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@pytest.mark.asyncio
async def test_close_period_future_month(mock_datetime, async_db_mock, mock_user_manager, mock_background_tasks):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    with pytest.raises(PayrollInvalidPeriodError) as exc:
        await payroll_service.close_period(async_db_mock, 6, 2024, mock_user_manager, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_close_period_already_closed(mock_get_by_month, mock_datetime, async_db_mock, mock_user_manager,
                                           mock_background_tasks):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now
    mock_get_by_month.return_value = MagicMock()

    with pytest.raises(PayrollAlreadyClosedError) as exc:
        await payroll_service.close_period(async_db_mock, 4, 2024, mock_user_manager, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST


@patch("app.features.payroll.payroll_service.settings.TIMEZONE", "UTC")
@patch("app.features.payroll.payroll_service.datetime")
@patch("app.features.payroll.payroll_service.dispatch_closure_email_background")
@patch("app.features.payroll.payroll_service.audit_service.async_log_change", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.create", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.excel_service", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_close_period_success(mock_excel, mock_create, mock_get_by_month, mock_audit, mock_dispatch,
                                    mock_datetime, async_db_mock,
                              mock_user_manager, mock_background_tasks):
    mock_now = datetime(2024, 5, 15, tzinfo=ZoneInfo("UTC"))
    mock_datetime.now.return_value = mock_now

    mock_get_by_month.return_value = None
    mock_closure = PayrollClosure(id=99, month=4, year=2024, is_closed=True)
    mock_create.return_value = mock_closure

    mock_excel.generate_excel_report.return_value = BytesIO(b"data")

    maintainer = MagicMock(spec=User)
    maintainer.email = "main@test.com"
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [maintainer]
    async_db_mock.scalars.return_value = mock_scalars

    with patch("os.makedirs"), patch("builtins.open", new_callable=MagicMock()):
        result = await payroll_service.close_period(async_db_mock, 4, 2024, mock_user_manager, mock_background_tasks)

    assert result.id == mock_closure.id
    mock_create.assert_called_once_with(async_db_mock, month=4, year=2024, user_id=mock_user_manager.id, commit=False)
    assert async_db_mock.commit.call_count == 1
    mock_audit.assert_called_once_with(
        async_db_mock, mock_user_manager.id, "CLOSE", new_model=mock_closure
    )
    mock_background_tasks.add_task.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("constraint", "expected_error"),
    [
        ("uq_payroll_closures_active_period", PayrollAlreadyClosedError),
        ("fk_payroll_closures_closed_by", IntegrityError),
    ],
)
async def test_close_period_rolls_back_conflict_and_removes_report(
    mocker, tmp_path, async_db_mock, mock_user_manager, mock_background_tasks,
    constraint, expected_error,
):
    mocker.patch("app.features.payroll.payroll_service.settings.UPLOAD_DIR", str(tmp_path))
    async_db_mock.rollback = AsyncMock()
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.get_by_month",
        new_callable=AsyncMock, return_value=None,
    )
    original = Exception("conflict")
    original.diag = SimpleNamespace(constraint_name=constraint)
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.create",
        new_callable=AsyncMock, side_effect=IntegrityError("INSERT", {}, original),
    )
    mocker.patch(
        "app.features.payroll.payroll_service.excel_service.generate_excel_report",
        return_value=BytesIO(b"report"),
    )

    with pytest.raises(expected_error):
        await payroll_service.close_period(
            async_db_mock, 4, 2024, mock_user_manager, mock_background_tasks,
        )

    async_db_mock.rollback.assert_awaited_once()
    assert list((tmp_path / "reports").glob("*.xlsx")) == []


@pytest.mark.asyncio
async def test_reopen_period_forbidden(async_db_mock, mock_user_manager, mock_background_tasks):
    with pytest.raises(PayrollPermissionError) as exc:
        await payroll_service.reopen_period(async_db_mock, 4, 2024, "Obs", mock_user_manager, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_403_FORBIDDEN


@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_reopen_period_not_found(mock_get_by_month, async_db_mock, mock_user_maintainer, mock_background_tasks):
    mock_get_by_month.return_value = None

    with pytest.raises(PayrollNotClosedError) as exc:
        await payroll_service.reopen_period(async_db_mock, 4, 2024, "Obs", mock_user_maintainer, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_404_NOT_FOUND


@patch("app.features.payroll.payroll_service.enqueue")
@patch("app.features.payroll.payroll_service.audit_service.async_log_change", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.delete", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_reopen_period_success(mock_delete, mock_get_by_month, mock_audit, mock_dispatch, async_db_mock,
                                     mock_user_maintainer,
                               mock_background_tasks):
    mock_closure = MagicMock(id=99)
    mock_get_by_month.return_value = mock_closure

    maintainer = MagicMock(spec=User)
    maintainer.email = "main@test.com"
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [maintainer]
    async_db_mock.scalars.return_value = mock_scalars

    result = await payroll_service.reopen_period(async_db_mock, 4, 2024, "Obs", mock_user_maintainer,
                                                 mock_background_tasks)

    assert result["status"] == "success"
    mock_delete.assert_called_once_with(async_db_mock, 4, 2024, mock_user_maintainer.id, "Obs")
    mock_audit.assert_called_once_with(
        async_db_mock, mock_user_maintainer.id, "REOPEN",
        entity="PAYROLL_CLOSURE", entity_id=mock_closure.id,
        old_data={"is_closed": True}, new_data={"is_closed": False}
    )
    mock_background_tasks.add_task.assert_not_called()


@pytest.mark.asyncio
async def test_upload_legacy_report_success(async_db_mock, mock_user_maintainer, mocker, tmp_path):
    mocker.patch("app.core.config.settings.UPLOAD_DIR", str(tmp_path))
    mock_closure = MagicMock(id=1, month=4, year=2024)
    mock_scalars = MagicMock()
    mock_scalars.first.return_value = mock_closure
    async_db_mock.scalars.return_value = mock_scalars

    await payroll_service.upload_legacy_report(async_db_mock, 1, "test.pdf", b"%PDF-1.4\nbody")
    assert (tmp_path / mock_closure.report_path).read_bytes() == b"%PDF-1.4\nbody"

    async_db_mock.commit.assert_called_once()
    assert mock_closure.report_path.startswith("reports/legacy/folha_ponto_04_2024_")
    assert mock_closure.report_path.endswith(".pdf")


@pytest.mark.asyncio
async def test_upload_legacy_report_not_found(async_db_mock, mock_user_maintainer):
    mock_scalars = MagicMock()
    mock_scalars.first.return_value = None
    async_db_mock.scalars.return_value = mock_scalars

    with pytest.raises(PayrollClosureNotFoundError) as exc:
        await payroll_service.upload_legacy_report(async_db_mock, 1, "test.pdf", b"data")
    assert exc.value.status_code == status.HTTP_404_NOT_FOUND


@patch("app.features.payroll.payroll_service.async_payroll_repository", new_callable=AsyncMock)
async def test_validate_period_open_closed(mock_repo, db_session_mock):
    mock_repo.get_by_month.return_value = MagicMock()
    target_date = date(2024, 4, 15)
    with pytest.raises(PayrollPeriodClosedError) as exc:
        await payroll_service.async_validate_period_open(db_session_mock, target_date)
    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST


@patch("app.features.payroll.payroll_service.async_payroll_repository", new_callable=AsyncMock)
async def test_validate_period_open_success(mock_repo, db_session_mock):
    mock_repo.get_by_month.return_value = None
    await payroll_service.async_validate_period_open(db_session_mock, date(2024, 4, 15))


@patch("app.features.payroll.payroll_service.email_service.send_payroll_email")
@patch("os.path.exists", return_value=True)
def test_dispatch_closure_email_background_with_attachment(mock_exists, mock_send):
    from app.features.payroll.payroll_service import dispatch_closure_email_background
    with patch("builtins.open", mock_open(read_data=b"dummycontent")):
        dispatch_closure_email_background(4, 2024, "User", "reports/file.xlsx", ["admin@test.com"])
    mock_send.assert_called_once()


@patch("app.features.payroll.payroll_service.email_service.send_payroll_email")
@patch("os.path.exists", return_value=False)
def test_dispatch_closure_email_background_no_attachment(mock_exists, mock_send):
    from app.features.payroll.payroll_service import dispatch_closure_email_background
    dispatch_closure_email_background(4, 2024, "User", "reports/file.xlsx", ["admin@test.com"])
    mock_send.assert_called_once()


@patch("app.features.payroll.payroll_service.email_service.send_payroll_email", side_effect=Exception("Email error"))
@patch("app.features.payroll.payroll_service.logger.exception")
def test_dispatch_closure_email_background_error(mock_log, mock_send):
    from app.features.payroll.payroll_service import dispatch_closure_email_background
    dispatch_closure_email_background(4, 2024, "User", "reports/file.xlsx", ["admin@test.com"])
    mock_log.assert_called_once()


@patch("app.features.payroll.payroll_service.excel_service.generate_excel_report",
       side_effect=Exception("Excel generation error"))
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_close_period_excel_error(mock_get_by_month, mock_gen, async_db_mock, mock_user_manager,
                                        mock_background_tasks):
    mock_get_by_month.return_value = None
    with pytest.raises(PayrollReportGenerationError) as exc:
        await payroll_service.close_period(async_db_mock, 4, 2024, mock_user_manager, mock_background_tasks)
    assert exc.value.status_code == status.HTTP_400_BAD_REQUEST
    assert "Excel generation error" in exc.value.detail


@pytest.mark.asyncio
async def test_async_validate_period_open_success_and_closed():
    from datetime import date
    from app.features.payroll.payroll_exceptions import PayrollPeriodClosedError
    mock_db = AsyncMock()

    with patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month",
               new_callable=AsyncMock) as mock_get:
        mock_get.return_value = None
        await payroll_service.async_validate_period_open(db=mock_db, target_date=date(2026, 7, 1))

        mock_get.return_value = MagicMock()
        async def _run_payroll():
            await payroll_service.async_validate_period_open(db=mock_db, target_date=date(2026, 7, 1))
        with pytest.raises(PayrollPeriodClosedError):
            await _run_payroll()


@pytest.mark.asyncio
async def test_get_report_file_path_success(async_db_mock, mocker, tmp_path):
    closure = MagicMock(spec=PayrollClosure)
    closure.id = 10
    closure.report_path = "reports/folha_ponto_10_2026.xlsx"

    scalars_mock = MagicMock()
    scalars_mock.first.return_value = closure
    async_db_mock.scalars.return_value = scalars_mock

    mocker.patch('app.core.config.settings.UPLOAD_DIR', str(tmp_path))
    (tmp_path / 'reports').mkdir()
    (tmp_path / closure.report_path).write_bytes(b'synthetic workbook')

    path, name = await payroll_service.get_report_file_path(async_db_mock, 10)
    assert name == "folha_ponto_10_2026.xlsx"
    assert "reports/folha_ponto_10_2026.xlsx" in path


@pytest.mark.asyncio
async def test_get_report_file_path_not_found(async_db_mock):
    scalars_mock = MagicMock()
    scalars_mock.first.return_value = None
    async_db_mock.scalars.return_value = scalars_mock

    with pytest.raises(PayrollClosureNotFoundError):
        await payroll_service.get_report_file_path(async_db_mock, 999)


@pytest.mark.asyncio
async def test_get_report_file_path_no_report_path(async_db_mock):
    closure = MagicMock(spec=PayrollClosure)
    closure.id = 10
    closure.report_path = None

    scalars_mock = MagicMock()
    scalars_mock.first.return_value = closure
    async_db_mock.scalars.return_value = scalars_mock

    with pytest.raises(PayrollClosureNotFoundError):
        await payroll_service.get_report_file_path(async_db_mock, 10)


@pytest.mark.asyncio
async def test_get_report_file_path_file_missing_on_disk(async_db_mock, mocker):
    closure = MagicMock(spec=PayrollClosure)
    closure.id = 10
    closure.report_path = "reports/missing.xlsx"

    scalars_mock = MagicMock()
    scalars_mock.first.return_value = closure
    async_db_mock.scalars.return_value = scalars_mock

    mocker.patch("os.path.exists", return_value=False)

    with pytest.raises(PayrollClosureNotFoundError):
        await payroll_service.get_report_file_path(async_db_mock, 10)


@patch("app.features.payroll.payroll_service.dispatch_closure_email_background")
@patch("app.features.payroll.payroll_service.audit_service.async_log_change", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.create", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.excel_service.generate_excel_report")
@pytest.mark.asyncio
async def test_close_period_with_period_schema(
        mock_excel, mock_get_by_month, mock_create, mock_audit, mock_dispatch,
        async_db_mock, mock_user_manager, mock_background_tasks
):
    mock_get_by_month.return_value = None
    mock_excel.return_value = BytesIO(b"data")
    mock_closure = PayrollClosure(id=1, month=4, year=2024, is_closed=True, report_path="reports/test.xlsx")
    mock_create.return_value = mock_closure

    maintainer = MagicMock(spec=User)
    maintainer.email = "main@test.com"
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [maintainer]
    async_db_mock.scalars.return_value = mock_scalars

    period_schema = MagicMock()
    period_schema.month = 4
    period_schema.year = 2024

    with patch("os.makedirs"), patch("builtins.open", new_callable=MagicMock()):
        result = await payroll_service.close_period(
            async_db_mock, current_user=mock_user_manager, background_tasks=mock_background_tasks, period=period_schema
        )
    assert result.id == mock_closure.id


@patch("app.features.payroll.payroll_service.enqueue")
@patch("app.features.payroll.payroll_service.audit_service.async_log_change", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.get_by_month", new_callable=AsyncMock)
@patch("app.features.payroll.payroll_service.async_payroll_repository.delete", new_callable=AsyncMock)
@pytest.mark.asyncio
async def test_reopen_period_with_period_schema(
        mock_delete, mock_get_by_month, mock_audit, mock_dispatch,
        async_db_mock, mock_user_maintainer, mock_background_tasks
):
    mock_closure = MagicMock(id=99)
    mock_get_by_month.return_value = mock_closure

    maintainer = MagicMock(spec=User)
    maintainer.email = "main@test.com"
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = [maintainer]
    async_db_mock.scalars.return_value = mock_scalars

    period_schema = MagicMock()
    period_schema.month = 4
    period_schema.year = 2024
    period_schema.observation = "Obs schema"

    result = await payroll_service.reopen_period(
        async_db_mock, current_user=mock_user_maintainer, background_tasks=mock_background_tasks, period=period_schema
    )
    assert result["status"] == "success"
    mock_delete.assert_called_once_with(async_db_mock, 4, 2024, mock_user_maintainer.id, "Obs schema")


@pytest.mark.asyncio
async def test_upload_legacy_report_with_upload_file(async_db_mock, mocker, tmp_path):
    from fastapi import UploadFile
    mocker.patch("app.core.config.settings.UPLOAD_DIR", str(tmp_path))
    mock_closure = MagicMock(id=1, month=4, year=2024)
    mock_scalars = MagicMock()
    mock_scalars.first.return_value = mock_closure
    async_db_mock.scalars.return_value = mock_scalars

    upload = UploadFile(filename="legacy_file.pdf", file=BytesIO(b"%PDF-1.4\nbody"))
    res = await payroll_service.upload_legacy_report(async_db_mock, closure_id=1, upload_file=upload)
    assert (tmp_path / mock_closure.report_path).read_bytes() == b"%PDF-1.4\nbody"

    assert res["status"] == "success"
    assert mock_closure.report_path.endswith(".pdf")


@pytest.mark.asyncio
async def test_legacy_report_commit_failure_removes_new_file(mocker, async_db_mock, tmp_path):
    mocker.patch("app.core.config.settings.UPLOAD_DIR", str(tmp_path))
    closure = MagicMock(id=1, month=4, year=2024, report_path="reports/old.xlsx")
    result = MagicMock()
    result.first.return_value = closure
    async_db_mock.scalars.return_value = result
    async_db_mock.commit.side_effect = RuntimeError("commit failed")
    async_db_mock.rollback = AsyncMock()
    with pytest.raises(RuntimeError, match="commit failed"):
        await payroll_service.upload_legacy_report(async_db_mock, 1, "test.pdf", b"%PDF-1.4\nbody")
    assert list((tmp_path / "reports" / "legacy").iterdir()) == []
    async_db_mock.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_close_period_generic_exception_rolls_back_and_unlinks(
    mocker, tmp_path, async_db_mock, mock_user_manager, mock_background_tasks
):
    mocker.patch("app.features.payroll.payroll_service.settings.UPLOAD_DIR", str(tmp_path))
    async_db_mock.rollback = AsyncMock()
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.get_by_month",
        new_callable=AsyncMock, return_value=None,
    )
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.create",
        new_callable=AsyncMock, side_effect=RuntimeError("db failure"),
    )
    mocker.patch(
        "app.features.payroll.payroll_service.excel_service.generate_excel_report",
        return_value=BytesIO(b"report"),
    )

    with pytest.raises(RuntimeError, match="db failure"):
        await payroll_service.close_period(async_db_mock, 4, 2024, mock_user_manager, mock_background_tasks)

    async_db_mock.rollback.assert_awaited_once()
    assert list((tmp_path / "reports").glob("*.xlsx")) == []


@pytest.mark.asyncio
async def test_close_and_reopen_period_with_async_session_runs_sync_lock(
    mocker, tmp_path, mock_user_maintainer, mock_background_tasks
):
    from sqlalchemy.ext.asyncio import AsyncSession

    mocker.patch("app.features.payroll.payroll_service.settings.UPLOAD_DIR", str(tmp_path))
    session = MagicMock(spec=AsyncSession)
    mock_lock = mocker.patch("app.features.payroll.payroll_service.lock_payroll_periods")

    async def fake_run_sync(fn):
        return fn(MagicMock())

    session.run_sync = AsyncMock(side_effect=fake_run_sync)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    scalars_mock = MagicMock()
    scalars_mock.all.return_value = []
    session.scalars = AsyncMock(return_value=scalars_mock)

    mock_closure = PayrollClosure(id=55, month=4, year=2024, is_closed=True)
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.get_by_month",
        new_callable=AsyncMock, side_effect=[None, mock_closure],
    )
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.create",
        new_callable=AsyncMock, return_value=mock_closure,
    )
    mocker.patch(
        "app.features.payroll.payroll_service.async_payroll_repository.delete",
        new_callable=AsyncMock,
    )
    mocker.patch(
        "app.features.payroll.payroll_service.excel_service.generate_excel_report",
        return_value=BytesIO(b"report"),
    )
    mocker.patch("app.features.payroll.payroll_service.audit_service.async_log_change", new_callable=AsyncMock)

    await payroll_service.close_period(session, 4, 2024, mock_user_maintainer, mock_background_tasks)
    await payroll_service.reopen_period(session, 4, 2024, "Obs", mock_user_maintainer, mock_background_tasks)

    assert session.run_sync.await_count == 2
    assert mock_lock.call_count == 2
