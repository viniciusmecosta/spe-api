from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from app.core.config import settings
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.adjustments.adjustment_schemas import AdjustmentRequestResponse
from app.features.adjustments.adjustment_service import AdjustmentService
from app.features.users.user_models import User, UserWorkScheduleConfig
from app.main import app  # noqa: F401
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType, UserRole

TZ = ZoneInfo(settings.TIMEZONE)


@pytest_asyncio.fixture
async def user_with_schedules(async_db_session):
    emp = User(
        id=10,
        username="emp_sched",
        name="Colaborador Expediente",
        password_hash="x",
        role=UserRole.EMPLOYEE,
        is_active=True,
    )
    # Vigência antiga (Jan–Jun 2026) na segunda-feira (weekday=0): 07:00-11:00 e 12:00-16:00
    old_monday = UserWorkScheduleConfig(
        user_id=10,
        day_of_week=0,
        daily_minutes=480,
        entry_1=time(7, 0),
        exit_1=time(11, 0),
        entry_2=time(12, 0),
        exit_2=time(16, 0),
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 6, 30),
    )
    # Vigência atual (Jul 2026+) na segunda-feira (weekday=0): 08:00-12:00 e 13:00-17:00
    cur_monday = UserWorkScheduleConfig(
        user_id=10,
        day_of_week=0,
        daily_minutes=480,
        entry_1=time(8, 0),
        exit_1=time(12, 0),
        entry_2=time(13, 0),
        exit_2=time(17, 0),
        valid_from=date(2026, 7, 1),
        valid_until=None,
    )
    # Sábado (weekday=5): 1 turno 08:00-12:00
    saturday = UserWorkScheduleConfig(
        user_id=10,
        day_of_week=5,
        daily_minutes=240,
        entry_1=time(8, 0),
        exit_1=time(12, 0),
        entry_2=None,
        exit_2=None,
        valid_from=date(2026, 1, 1),
        valid_until=None,
    )
    # Quarta-feira (weekday=2): legado somente daily_minutes sem horários fixos
    wednesday_legacy = UserWorkScheduleConfig(
        user_id=10,
        day_of_week=2,
        daily_minutes=360,
        entry_1=None,
        exit_1=None,
        entry_2=None,
        exit_2=None,
        valid_from=date(2026, 1, 1),
        valid_until=None,
    )
    async_db_session.add_all([emp, old_monday, cur_monday, saturday, wednesday_legacy])
    await async_db_session.commit()
    return emp


@pytest.mark.asyncio
async def test_expected_schedule_resolves_historical_single_shift_legacy_and_day_off(
    async_db_session, user_with_schedules
):
    # 2026-03-02 = segunda-feira (vigência antiga 07:00-11:00 / 12:00-16:00)
    adj_old = AdjustmentRequest(
        id=1001,
        user_id=10,
        adjustment_type=AdjustmentType.FORGOT_PUNCH,
        target_date=date(2026, 3, 2),
        record_type=RecordType.ENTRY,
        time=time(7, 5),
        reason_text="Esqueci entrada",
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 3, 2, 9, 0, tzinfo=TZ),
    )
    # 2026-08-03 = segunda-feira (vigência atual 08:00-12:00 / 13:00-17:00)
    adj_cur = AdjustmentRequest(
        id=1002,
        user_id=10,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        target_date=date(2026, 8, 3),
        amount_minutes=40,
        work_excess_minutes=30,
        early_return_minutes=10,
        reason_text="Excedente",
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 8, 3, 18, 0, tzinfo=TZ),
    )
    # 2026-08-08 = sábado (1 turno 08:00-12:00)
    adj_sat = AdjustmentRequest(
        id=1003,
        user_id=10,
        adjustment_type=AdjustmentType.FORGOT_PUNCH,
        target_date=date(2026, 8, 8),
        record_type=RecordType.EXIT,
        time=time(12, 10),
        reason_text="Esqueci saída sábado",
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 8, 8, 13, 0, tzinfo=TZ),
    )
    # 2026-08-05 = quarta-feira (legado somente daily_minutes=360)
    adj_wed = AdjustmentRequest(
        id=1004,
        user_id=10,
        adjustment_type=AdjustmentType.WAIVER,
        target_date=date(2026, 8, 5),
        amount_minutes=120,
        reason_text="Atestado",
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 8, 5, 13, 0, tzinfo=TZ),
    )
    # 2026-08-09 = domingo (sem expediente cadastrado)
    adj_sun = AdjustmentRequest(
        id=1005,
        user_id=10,
        adjustment_type=AdjustmentType.FORGOT_PUNCH,
        target_date=date(2026, 8, 9),
        record_type=RecordType.ENTRY,
        time=time(9, 0),
        reason_text="Plantão domingo",
        status=AdjustmentStatus.PENDING,
        created_at=datetime(2026, 8, 9, 10, 0, tzinfo=TZ),
    )
    async_db_session.add_all([adj_old, adj_cur, adj_sat, adj_wed, adj_sun])
    await async_db_session.commit()

    service = AdjustmentService(db=async_db_session)
    loaded = await service.repo.get_all(async_db_session)
    enriched = await service._enrich_adjustments_with_records(async_db_session, loaded)
    by_id = {
        a.id: AdjustmentRequestResponse.model_validate(a).model_dump(mode="json")
        for a in enriched
    }

    assert by_id[1001]["expected_schedule"] == {
        "entry_1": "07:00",
        "exit_1": "11:00",
        "entry_2": "12:00",
        "exit_2": "16:00",
        "daily_minutes": 480,
    }
    assert by_id[1002]["expected_schedule"] == {
        "entry_1": "08:00",
        "exit_1": "12:00",
        "entry_2": "13:00",
        "exit_2": "17:00",
        "daily_minutes": 480,
    }
    assert by_id[1003]["expected_schedule"] == {
        "entry_1": "08:00",
        "exit_1": "12:00",
        "entry_2": None,
        "exit_2": None,
        "daily_minutes": 240,
    }
    assert by_id[1004]["expected_schedule"] == {
        "entry_1": None,
        "exit_1": None,
        "entry_2": None,
        "exit_2": None,
        "daily_minutes": 360,
    }
    assert by_id[1005]["expected_schedule"] is None
