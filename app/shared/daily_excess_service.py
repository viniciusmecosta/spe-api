import logging
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.holidays.holiday_models import Holiday
from app.features.payroll.payroll_models import PayrollClosure
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_models import UserWorkScheduleConfig
from app.shared.daily_excess_composition import (
    build_daily_excess_reason_text,
    split_excess_minutes,
)
from app.shared.enums import (
    AdjustmentStatus,
    AdjustmentType,
    DayOfWeek,
    RecordType,
)
from app.shared.time_calculation_service import (
    approved_waivers,
    time_calculation_service,
    waiver_for_calculation,
)
from app.shared.work_schedule_time import schedule_expected_seconds

logger = logging.getLogger(__name__)


class DailyExcessService:
    def _create_daily_excess_adjustment(
        self, user_id: int, target_date: date, day_records: list[TimeRecord], accounted
    ) -> AdjustmentRequest | None:
        if accounted.total_excess_seconds <= 0:
            return None
        comp = split_excess_minutes(
            accounted.total_excess_seconds,
            accounted.early_return_seconds,
        )
        if comp.total_minutes <= 0:
            return None

        last_exit = next(
            (r for r in reversed(day_records) if r.record_type == RecordType.EXIT),
            None
        )
        exit_time = last_exit.record_datetime.time() if last_exit else None

        return AdjustmentRequest(
            user_id=user_id,
            adjustment_type=AdjustmentType.DAILY_EXCESS,
            target_date=target_date,
            time=exit_time,
            amount_minutes=comp.total_minutes,
            work_excess_minutes=comp.work_excess_minutes,
            early_return_minutes=comp.early_return_minutes,
            reason_text=build_daily_excess_reason_text(
                comp.work_excess_minutes, comp.early_return_minutes
            ),
            status=AdjustmentStatus.PENDING,
        )

    def _is_excess_applicable(self, schedule: UserWorkScheduleConfig | None, day_records: list) -> bool:
        return bool(
            schedule and
            getattr(schedule, 'is_daily_excess_enabled', False) and
            schedule_expected_seconds(schedule) > 0 and
            day_records
        )

    def evaluate_user_day_sync(self, db: Session, user_id: int, target_date: date, overwrite_reviewed: bool = False):
        tz = ZoneInfo(settings.TIMEZONE)
        payroll_closed = db.query(PayrollClosure).filter(
            PayrollClosure.month == target_date.month,
            PayrollClosure.year == target_date.year,
            PayrollClosure.is_closed.is_(True),
            PayrollClosure.deleted_at.is_(None)
        ).first()
        if payroll_closed:
            logger.info(f"Ignorando avaliacao de excedente (sync): Folha fechada {target_date.month}/{target_date.year} (user_id={user_id})")
            return

        has_extra_time = db.query(AdjustmentRequest).filter(
            AdjustmentRequest.user_id == user_id,
            AdjustmentRequest.target_date == target_date,
            AdjustmentRequest.adjustment_type == AdjustmentType.EXTRA_TIME,
            AdjustmentRequest.deleted_at.is_(None)
        ).first()
        if has_extra_time:
            logger.info(f"Ignorando avaliacao de excedente (sync): Ja existe EXTRA_TIME para {target_date} (user_id={user_id})")
            return

        start_of_day = datetime.combine(target_date, time.min, tzinfo=tz)
        end_of_day = datetime.combine(target_date, time.max, tzinfo=tz)

        day_records = db.query(TimeRecord).filter(
            TimeRecord.user_id == user_id,
            TimeRecord.record_datetime >= start_of_day,
            TimeRecord.record_datetime <= end_of_day,
            TimeRecord.deleted_at.is_(None),
            TimeRecord.is_ignored.is_(False),
        ).order_by(TimeRecord.record_datetime.asc()).all()

        target_day = DayOfWeek.from_date(target_date)
        schedule = db.query(UserWorkScheduleConfig).filter(
            UserWorkScheduleConfig.user_id == user_id,
            UserWorkScheduleConfig.day_of_week == target_day.value,
            UserWorkScheduleConfig.valid_from <= target_date,
            (UserWorkScheduleConfig.valid_until.is_(None) | (UserWorkScheduleConfig.valid_until >= target_date)),
            ~exists(select(Holiday.id).where(Holiday.date == target_date)),
        ).order_by(UserWorkScheduleConfig.valid_from.desc()).first()

        day_adjustments = db.query(AdjustmentRequest).filter(
            AdjustmentRequest.user_id == user_id,
            AdjustmentRequest.target_date == target_date,
            AdjustmentRequest.deleted_at.is_(None),
        ).all()
        existing_adjustments = [
            adj for adj in day_adjustments if adj.adjustment_type == AdjustmentType.DAILY_EXCESS
        ]
        waiver_adj = waiver_for_calculation(approved_waivers(day_adjustments, target_date))
        has_reviewed = any(
            adj.status in (AdjustmentStatus.APPROVED, AdjustmentStatus.REJECTED)
            for adj in existing_adjustments
        )
        if has_reviewed and not overwrite_reviewed:
            return

        for adj in existing_adjustments:
            db.delete(adj)

        if self._is_excess_applicable(schedule, day_records):
            accounted = time_calculation_service.calculate_accounted_time(
                day_records=day_records,
                schedule=schedule,
                daily_excess_adj=None,
                waiver_adj=waiver_adj,
            )
            new_adj = self._create_daily_excess_adjustment(user_id, target_date, day_records, accounted)
            if new_adj:
                db.add(new_adj)


daily_excess_service = DailyExcessService()
