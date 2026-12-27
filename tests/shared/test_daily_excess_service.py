from datetime import date, datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_models import UserWorkScheduleConfig
from app.shared.daily_excess_service import DailyExcessService
from app.shared.enums import AdjustmentStatus, AdjustmentType, DayOfWeek, RecordType
from app.shared.time_calculation_service import DailyAccountedResult


@pytest.fixture
def excess_service():
    return DailyExcessService()


@pytest.mark.parametrize(("status", "overwrite"), [
    (AdjustmentStatus.PENDING, False), (AdjustmentStatus.APPROVED, True),
])
def test_evaluate_user_day_sync_with_lunch_and_work_excess(excess_service, status, overwrite):
    tz = ZoneInfo("America/Sao_Paulo")
    dt1 = datetime(2026, 8, 1, 8, 0, tzinfo=tz)
    dt2 = datetime(2026, 8, 1, 19, 0, tzinfo=tz)
    r1 = TimeRecord(id=1, user_id=10, record_datetime=dt1, record_type=RecordType.ENTRY)
    r2 = TimeRecord(id=2, user_id=10, record_datetime=dt2, record_type=RecordType.EXIT)

    schedule = UserWorkScheduleConfig(
        id=1,
        user_id=10,
        day_of_week=DayOfWeek.SABADO.value,
        daily_minutes=480, is_daily_excess_enabled=True,
        valid_from=date(2026, 1, 1),
        valid_until=None,
    )

    old_adj = AdjustmentRequest(
        id=99,
        user_id=10,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 8, 1),
        status=status
    )

    mock_db = MagicMock()
    mock_q_payroll = MagicMock()
    mock_q_payroll.filter.return_value.first.return_value = None
    
    mock_q_extratime = MagicMock()
    mock_q_extratime.filter.return_value.first.return_value = None
    
    mock_q_records = MagicMock()
    mock_q_records.filter.return_value.order_by.return_value.all.return_value = [r1, r2]
    
    mock_q_schedule = MagicMock()
    mock_q_schedule.filter.return_value.order_by.return_value.first.return_value = schedule
    mock_q_schedule.filter.return_value.first.return_value = schedule
    
    mock_q_dailyexcess = MagicMock()
    mock_q_dailyexcess.filter.return_value.all.return_value = [old_adj]

    def query_side_effect(model):
        if model.__name__ == 'PayrollClosure':
            return mock_q_payroll
        elif model.__name__ == 'AdjustmentRequest':
            pass
        elif model.__name__ == 'TimeRecord':
            return mock_q_records
        elif model.__name__ == 'UserWorkScheduleConfig':
            return mock_q_schedule
        return MagicMock()
    
    mock_db.query.side_effect = query_side_effect
    
    mock_adj_filter = MagicMock()
    mock_adj_filter.first.side_effect = [None]
    mock_adj_filter.all.return_value = [old_adj]
    
    mock_q_adj = MagicMock()
    mock_q_adj.filter.return_value = mock_adj_filter
    
    def query_side_effect_fixed(model):
        if model.__name__ == 'PayrollClosure': return mock_q_payroll
        if model.__name__ == 'TimeRecord': return mock_q_records
        if model.__name__ == 'UserWorkScheduleConfig': return mock_q_schedule
        if model.__name__ == 'AdjustmentRequest': return mock_q_adj
        return MagicMock()
        
    mock_db.query.side_effect = query_side_effect_fixed


    with patch("app.shared.time_calculation_service.time_calculation_service.calculate_accounted_time") as mock_calc:
        mock_calc.return_value = DailyAccountedResult(
            raw_seconds=39600.0,
            excess_work_seconds=7200.0,
            excess_lunch_seconds=0.0,
            early_return_seconds=1800.0,
            total_excess_seconds=9000.0,
            approved_seconds=0.0,
            accounted_seconds=28800.0,
            has_schedule=True,
            has_lunch_rule=True,
        )
        excess_service.evaluate_user_day_sync(mock_db, 10, date(2026, 8, 1), overwrite_reviewed=overwrite)

    mock_db.delete.assert_called_once_with(old_adj)
    mock_db.add.assert_called_once()
    new_adj = mock_db.add.call_args[0][0]
    assert isinstance(new_adj, AdjustmentRequest)
    assert new_adj.amount_hours == 2.5
    assert "120min de jornada excedente" in new_adj.reason_text
    assert "30min de almoço adiantado" in new_adj.reason_text
    assert new_adj.time == dt2.time()


def test_evaluate_user_day_sync_legacy_extra_time_ignored(excess_service):
    sync_db_mock = MagicMock()
    mock_query = sync_db_mock.query.return_value
    mock_filter = mock_query.filter.return_value
    mock_filter.first.side_effect = [None, MagicMock()]
    excess_service.evaluate_user_day_sync(sync_db_mock, 10, date(2026, 8, 1))
    assert mock_filter.first.call_count == 2


def test_evaluate_user_day_sync_reviewed_preserved(excess_service):
    tz = ZoneInfo("America/Sao_Paulo")
    dt1 = datetime(2026, 8, 1, 8, 0, tzinfo=tz)
    r1 = TimeRecord(id=1, user_id=10, record_datetime=dt1, record_type=RecordType.ENTRY)
    approved_adj = AdjustmentRequest(
        id=99,
        user_id=10,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 8, 1),
        status=AdjustmentStatus.APPROVED,
    )
    sync_db_mock = MagicMock()
    mock_filter = sync_db_mock.query.return_value.filter.return_value
    mock_filter.first.side_effect = [None, None, None, None]
    mock_order = mock_filter.order_by.return_value
    mock_order.all.return_value = [r1]
    mock_filter.all.return_value = [approved_adj]

    excess_service.evaluate_user_day_sync(sync_db_mock, 10, date(2026, 8, 1), overwrite_reviewed=False)
    sync_db_mock.delete.assert_not_called()


def test_evaluate_user_day_sync_payroll_closed(excess_service):
    sync_db_mock = MagicMock()
    mock_filter = sync_db_mock.query.return_value.filter.return_value
    mock_filter.first.return_value = MagicMock()
    excess_service.evaluate_user_day_sync(sync_db_mock, 10, date(2026, 8, 1))
    assert mock_filter.first.call_count == 1


def test_create_daily_excess_adjustment_returns_none_when_no_excess(excess_service):
    accounted = DailyAccountedResult(
        raw_seconds=28800.0,
        excess_work_seconds=0.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=0.0,
        total_excess_seconds=0.0,
        approved_seconds=0.0,
        accounted_seconds=28800.0,
        has_schedule=True,
        has_lunch_rule=False,
    )
    assert excess_service._create_daily_excess_adjustment(10, date(2026, 8, 1), [], accounted) is None


def test_create_daily_excess_adjustment_persists_structured_composition(excess_service):
    tz = ZoneInfo("America/Sao_Paulo")
    dt_exit = datetime(2026, 8, 1, 18, 40, tzinfo=tz)
    r_exit = TimeRecord(id=2, user_id=10, record_datetime=dt_exit, record_type=RecordType.EXIT)
    accounted = DailyAccountedResult(
        raw_seconds=31200.0,
        excess_work_seconds=1800.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=600.0,
        total_excess_seconds=2400.0,
        approved_seconds=0.0,
        accounted_seconds=28800.0,
        has_schedule=True,
        has_lunch_rule=True,
    )

    adj = excess_service._create_daily_excess_adjustment(10, date(2026, 8, 1), [r_exit], accounted)

    assert adj is not None
    assert adj.amount_minutes == 40
    assert adj.work_excess_minutes == 30
    assert adj.early_return_minutes == 10
    assert adj.work_excess_minutes + adj.early_return_minutes == adj.amount_minutes
    assert adj.reason_text == "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado"
    assert adj.time == dt_exit.time()


def test_create_daily_excess_adjustment_returns_none_when_seconds_round_to_zero(excess_service):
    accounted = DailyAccountedResult(
        raw_seconds=28820.0,
        excess_work_seconds=20.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=10.0,
        total_excess_seconds=20.0,
        approved_seconds=0.0,
        accounted_seconds=28800.0,
        has_schedule=True,
        has_lunch_rule=True,
    )

    assert excess_service._create_daily_excess_adjustment(10, date(2026, 8, 1), [], accounted) is None


def test_create_daily_excess_adjustment_uses_canonical_half_up_minutes(excess_service):
    accounted = DailyAccountedResult(
        raw_seconds=28890.0,
        excess_work_seconds=90.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=30.0,
        total_excess_seconds=90.0,
        approved_seconds=0.0,
        accounted_seconds=28800.0,
        has_schedule=True,
        has_lunch_rule=True,
    )

    adj = excess_service._create_daily_excess_adjustment(10, date(2026, 8, 1), [], accounted)

    assert adj is not None
    assert adj.amount_minutes == 2
    assert adj.early_return_minutes == 1
    assert adj.work_excess_minutes == 1
    assert adj.reason_text == "Excedente automático detectado: 1min de jornada excedente, 1min de almoço adiantado"
