from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.database.payroll_lock import lock_payroll_periods
from app.database.session import AsyncSessionLocal
from app.features.adjustments.adjustment_models import (
    AdjustmentRequest,
    hours_to_minutes,
)
from app.features.daily_summaries.daily_summary_exceptions import (
    DailySummaryUnavailableError,
)
from app.features.daily_summaries.daily_summary_models import DailySummary
from app.features.daily_summaries.daily_summary_repository import (
    daily_summary_repository,
)
from app.features.daily_summaries.daily_summary_schemas import DaySummaryValues
from app.features.holidays.holiday_models import Holiday
from app.features.payroll.payroll_models import PayrollClosure
from app.features.system.system_models import AuditLog
from app.features.time_records.time_record_formatters import format_daily_records
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_models import User
from app.shared.daily_excess_composition import (
    QUANT_6,
    build_daily_excess_reason_text,
    is_valid_structured_decimal,
    split_excess_decimal,
    split_excess_minutes,
)
from app.shared.daily_excess_service import daily_excess_service
from app.shared.enums import AdjustmentStatus, AdjustmentType
from app.shared.time_calculation_service import (
    DailyAccountedResult,
    DailyTimeResult,
    PeriodTimeResult,
    time_calculation_service,
)
from app.shared.work_schedule_time import minutes_to_seconds, schedule_expected_seconds


def from_legacy_period(day: date, result: PeriodTimeResult) -> DaySummaryValues:
    daily = result.daily_results[day]
    accounted = result.daily_accounted_results.get(day)
    total_excess_sec = (
        accounted.total_excess_seconds
        if accounted is not None
        else result.total_excess_seconds
    )
    early_return_sec = accounted.early_return_seconds if accounted is not None else 0.0
    approved_sec = (
        accounted.approved_seconds
        if accounted is not None
        else result.total_approved_excess_seconds
    )
    if total_excess_sec < 0 or early_return_sec < 0 or approved_sec < 0:
        raise ValueError(f"Negative apuration value for {day}")

    comp = split_excess_decimal(total_excess_sec, early_return_sec)
    authorized_excess_minutes = (
        Decimal(str(approved_sec)) / Decimal(60)
    ).quantize(QUANT_6, rounding=ROUND_HALF_UP)
    if Decimal(str(approved_sec)) <= Decimal(str(total_excess_sec)):
        authorized_excess_minutes = min(authorized_excess_minutes, comp.excess_minutes)

    values = DaySummaryValues(
        worked_minutes=daily.gross_worked_seconds / 60,
        accounted_minutes=result.total_accounted_seconds / 60,
        expected_minutes=result.daily_expected_seconds[day] / 60,
        excess_minutes=comp.excess_minutes,
        authorized_excess_minutes=authorized_excess_minutes,
        missing_minutes=daily.missing_seconds / 60,
        waiver_minutes=daily.waiver_seconds / 60,
        work_excess_minutes=comp.work_excess_minutes,
        early_return_minutes=comp.early_return_minutes,
    )
    if any(value < 0 for value in vars(values).values()):
        raise ValueError(f"Negative apuration value for {day}")
    if values.authorized_excess_minutes > values.excess_minutes:
        raise ValueError(f"Authorized excess exceeds total excess for {day}")
    if values.accounted_minutes > values.worked_minutes:
        raise ValueError(f"Accounted time exceeds worked time for {day}")
    return values


class DailySummaryService:
    async def load_team_rows(
        self, session: Any, user_ids: list[int], first: date, last: date
    ) -> dict[int, dict[date, DailySummary]]:
        statement = select(DailySummary).where(
            DailySummary.user_id.in_(user_ids),
            DailySummary.apuration_date >= first,
            DailySummary.apuration_date <= last,
        ).execution_options(populate_existing=True)
        rows: dict[int, dict[date, DailySummary]] = {user_id: {} for user_id in user_ids}
        for row in (await session.scalars(statement)).all():
            rows[row.user_id][row.apuration_date] = row
        return rows

    async def load_rows_by_user_dates(
        self, session: Any, pairs: list[tuple[int, date]]
    ) -> dict[tuple[int, date], DailySummary]:
        if not pairs:
            return {}
        unique_pairs = list(dict.fromkeys(pairs))
        statement = select(DailySummary).where(
            tuple_(DailySummary.user_id, DailySummary.apuration_date).in_(unique_pairs)
        ).execution_options(populate_existing=True)
        rows = (await session.scalars(statement)).all()
        return {(row.user_id, row.apuration_date): row for row in rows}

    async def _load_period_rows(
        self, session: Any, user_id: int, first: date, last: date
    ) -> dict[date, DailySummary]:
        return (await self.load_team_rows(session, [user_id], first, last))[user_id]

    @staticmethod
    def _requires_saved_summary(day_records, day_adjustments) -> bool:
        relevant_types = {
            AdjustmentType.FORGOT_PUNCH,
            AdjustmentType.PUNCH_NOT_COUNTED,
            AdjustmentType.DELETE_PUNCH,
            AdjustmentType.WAIVER,
            AdjustmentType.EXTRA_TIME,
            AdjustmentType.DAILY_EXCESS,
        }
        return bool(day_records) or any(
            adjustment.deleted_at is None
            and adjustment.status == AdjustmentStatus.APPROVED
            and adjustment.adjustment_type in relevant_types
            for adjustment in day_adjustments
        )

    @staticmethod
    def _expected_seconds(row, schedule, is_holiday: bool) -> float:
        if row is not None:
            return minutes_to_seconds(row.expected_minutes)
        if schedule is not None and not is_holiday:
            return schedule_expected_seconds(schedule)
        return 0

    @staticmethod
    def _schedule_for_day(schedules, day: date):
        return next((
            item for item in schedules
            if item.day_of_week == day.weekday()
            and item.valid_from <= day
            and (item.valid_until is None or item.valid_until >= day)
        ), None)

    def _build_period_day(self, current, row, day_records, day_adjustments,
                          holiday_days, historical_schedules):
        if row is None and self._requires_saved_summary(day_records, day_adjustments):
            raise DailySummaryUnavailableError()
        entries, exits, punches, blocks = format_daily_records(day_records)
        is_holiday = current in holiday_days
        schedule = self._schedule_for_day(historical_schedules, current)
        expected = self._expected_seconds(row, schedule, is_holiday)
        gross = minutes_to_seconds(row.worked_minutes) if row is not None else 0
        net = minutes_to_seconds(row.accounted_minutes) if row is not None else 0
        waiver = minutes_to_seconds(row.waiver_minutes) if row is not None else 0
        unapproved = gross - net
        extra = max(0, net - expected) if historical_schedules else 0
        missing = minutes_to_seconds(row.missing_minutes) if row is not None else expected
        daily_result = DailyTimeResult(
            raw_worked_seconds=gross,
            waiver_seconds=waiver,
            unapproved_extra_seconds=unapproved,
            net_worked_seconds=net,
            gross_worked_seconds=gross,
            extra_seconds=extra,
            missing_seconds=missing,
            entries=entries,
            exits=exits,
            punches=punches,
            punch_blocks=blocks,
        )
        if row is not None:
            row_work = getattr(row, "work_excess_minutes", None)
            row_early = getattr(row, "early_return_minutes", None)
            total_excess_sec = float(Decimal(str(row.excess_minutes)) * Decimal(60))
            approved_sec = minutes_to_seconds(row.authorized_excess_minutes)
            if is_valid_structured_decimal(row_work, row_early, row.excess_minutes):
                excess_work_sec = float(Decimal(str(row_work)) * Decimal(60))
                early_return_sec = float(Decimal(str(row_early)) * Decimal(60))
                has_composition = True
            else:
                excess_work_sec = 0.0
                early_return_sec = 0.0
                has_composition = False
        else:
            total_excess_sec = 0.0
            approved_sec = 0.0
            excess_work_sec = 0.0
            early_return_sec = 0.0
            has_composition = True

        accounted_result = DailyAccountedResult(
            raw_seconds=gross - waiver,
            excess_work_seconds=excess_work_sec,
            excess_lunch_seconds=0,
            early_return_seconds=early_return_sec,
            total_excess_seconds=total_excess_sec,
            approved_seconds=approved_sec,
            accounted_seconds=net,
            has_schedule=expected > 0,
            has_lunch_rule=False,
            has_composition=has_composition,
        )
        approved_waiver = next((
            adjustment for adjustment in day_adjustments
            if adjustment.adjustment_type == AdjustmentType.WAIVER
            and adjustment.status == AdjustmentStatus.APPROVED
        ), None)
        totals = (
            net, gross, expected, waiver, unapproved, extra, missing,
            total_excess_sec,
            approved_sec,
        )
        return daily_result, accounted_result, expected, is_holiday, approved_waiver, totals

    def _reset_excess(self, session, user_id: int, day: date) -> None:
        previous_excess = list((session.scalars(
            select(AdjustmentRequest).where(
                AdjustmentRequest.user_id == user_id,
                AdjustmentRequest.target_date == day,
                AdjustmentRequest.adjustment_type == AdjustmentType.DAILY_EXCESS,
                AdjustmentRequest.deleted_at.is_(None),
            )
        )).all())
        for adjustment in previous_excess:
            adjustment.deleted_at = datetime.now(UTC)
        session.flush()
        daily_excess_service.evaluate_user_day_sync(
            session, user_id, day, overwrite_reviewed=True
        )
        session.flush()
        reviewed = [
            adjustment for adjustment in previous_excess
            if adjustment.status in (AdjustmentStatus.APPROVED, AdjustmentStatus.REJECTED)
        ]
        if reviewed:
            recalculated_minutes = session.scalar(
                select(AdjustmentRequest.amount_minutes).where(
                    AdjustmentRequest.user_id == user_id,
                    AdjustmentRequest.target_date == day,
                    AdjustmentRequest.adjustment_type == AdjustmentType.DAILY_EXCESS,
                    AdjustmentRequest.status == AdjustmentStatus.PENDING,
                    AdjustmentRequest.deleted_at.is_(None),
                )
            ) or 0
            self._audit_invalidated_excess(session, reviewed, recalculated_minutes, "SCHEDULE_CHANGED")

    @staticmethod
    def _audit_invalidated_excess(session, reviewed, recalculated_minutes: int, reason: str) -> None:
        for adjustment in reviewed:
            approved = 0
            if adjustment.status == AdjustmentStatus.APPROVED:
                approved = adjustment.approved_amount_minutes
                if approved is None:
                    approved = adjustment.amount_minutes
            session.add(AuditLog(
                action="INVALIDATE_DAILY_EXCESS",
                entity="ADJUSTMENT_REQUESTS",
                entity_id=adjustment.id,
                old_data={
                    "user_id": adjustment.user_id,
                    "target_date": adjustment.target_date.isoformat(),
                    "status": adjustment.status.value,
                    "excess_minutes": adjustment.amount_minutes,
                    "authorized_excess_minutes": approved,
                },
                new_data={"reason": reason, "recalculated_minutes": recalculated_minutes},
            ))

    @staticmethod
    def _adjustment_total_minutes(adjustment: AdjustmentRequest) -> int:
        if adjustment.amount_minutes is not None:
            return int(adjustment.amount_minutes)
        return hours_to_minutes(adjustment.amount_hours) or 0

    @staticmethod
    def _excess_is_current(
        existing_excess: list[AdjustmentRequest],
        current_minutes: int,
        current_work_minutes: int | None = None,
        current_early_minutes: int | None = None,
    ) -> bool:
        if not existing_excess and current_minutes == 0:
            return True
        if len(existing_excess) != 1:
            return False
        adj = existing_excess[0]
        if DailySummaryService._adjustment_total_minutes(adj) != current_minutes:
            return False
        if current_work_minutes is not None and current_early_minutes is not None:
            return (
                adj.work_excess_minutes == current_work_minutes
                and adj.early_return_minutes == current_early_minutes
            )
        return True

    def _refresh_excess(self, session, user_id, day, records, holidays,
                              historical_schedules, adjustments, period):
        accounted = period.daily_accounted_results.get(day)
        total_excess_sec = (
            accounted.total_excess_seconds
            if accounted is not None
            else period.total_excess_seconds
        )
        early_return_sec = accounted.early_return_seconds if accounted is not None else 0.0
        comp = split_excess_minutes(total_excess_sec, early_return_sec)
        current_minutes = comp.total_minutes

        reviewed = [
            adjustment for adjustment in adjustments
            if adjustment.adjustment_type == AdjustmentType.DAILY_EXCESS
            and adjustment.status in (AdjustmentStatus.APPROVED, AdjustmentStatus.REJECTED)
        ]
        changed_reviewed_value = (
            reviewed
            and self._adjustment_total_minutes(reviewed[0]) != current_minutes
        )
        if changed_reviewed_value:
            for adjustment in reviewed:
                adjustment.deleted_at = datetime.now(UTC)
            self._audit_invalidated_excess(
                session, reviewed, current_minutes, "Excedente do dia recalculado"
            )
            session.flush()

        existing_excess = [
            adjustment for adjustment in adjustments
            if adjustment.adjustment_type == AdjustmentType.DAILY_EXCESS
            and adjustment.deleted_at is None
        ]
        if self._excess_is_current(
            existing_excess,
            current_minutes,
            comp.work_excess_minutes,
            comp.early_return_minutes,
        ):
            return adjustments, period

        if (
            len(existing_excess) == 1
            and current_minutes > 0
            and self._adjustment_total_minutes(existing_excess[0]) == current_minutes
        ):
            target = existing_excess[0]
            target.work_excess_minutes = comp.work_excess_minutes
            target.early_return_minutes = comp.early_return_minutes
            target.reason_text = build_daily_excess_reason_text(
                comp.work_excess_minutes, comp.early_return_minutes
            )
            session.flush()
            return adjustments, period
        daily_excess_service.evaluate_user_day_sync(session, user_id, day)
        session.flush()
        adjustments = list((session.scalars(
            select(AdjustmentRequest).where(
                AdjustmentRequest.user_id == user_id,
                AdjustmentRequest.target_date == day,
                AdjustmentRequest.deleted_at.is_(None),
            )
        )).all())
        period = time_calculation_service.calculate_period_time(
            start_date=day,
            end_date=day,
            records=records,
            adjustments=adjustments,
            holidays=holidays,
            historical_schedules=historical_schedules,
        )
        return adjustments, period

    async def build_period(
        self, session: Any, user_id: int, first: date, last: date,
        records: list[TimeRecord], adjustments: list[AdjustmentRequest],
        holidays: list, historical_schedules: list,
        summaries: dict[date, DailySummary] | None = None,
    ) -> PeriodTimeResult:
        if summaries is None:
            summaries = await self._load_period_rows(session, user_id, first, last)

        records_by_day: dict[date, list[TimeRecord]] = {}
        for record in records:
            records_by_day.setdefault(record.record_datetime.date(), []).append(record)
        adjustments_by_day: dict[date, list[AdjustmentRequest]] = {}
        for adjustment in adjustments:
            adjustments_by_day.setdefault(adjustment.target_date, []).append(adjustment)
        holiday_days = {holiday.date for holiday in holidays}

        daily_results = {}
        daily_accounted_results = {}
        daily_expected = {}
        daily_is_holiday = {}
        daily_waivers = {}
        total_gross = total_net = total_expected = total_waiver = 0
        total_unapproved = total_extra = total_missing = 0
        total_excess = total_approved = 0
        current = first
        while current <= last:
            row = summaries.get(current)
            day_records = sorted(
                records_by_day.get(current, []), key=lambda record: record.record_datetime
            )
            day_adjustments = adjustments_by_day.get(current, [])
            result, accounted, expected, is_holiday, daily_waiver, totals = self._build_period_day(
                current, row, day_records, day_adjustments, holiday_days, historical_schedules
            )
            daily_results[current] = result
            daily_accounted_results[current] = accounted
            daily_expected[current] = expected
            daily_is_holiday[current] = is_holiday
            daily_waivers[current] = daily_waiver
            (day_net, day_gross, day_expected, day_waiver, day_unapproved,
             day_extra, day_missing, day_excess, day_approved) = totals
            total_net += day_net
            total_gross += day_gross
            total_expected += day_expected
            total_waiver += day_waiver
            total_unapproved += day_unapproved
            total_extra += day_extra
            total_missing += day_missing
            total_excess += day_excess
            total_approved += day_approved
            current += timedelta(days=1)

        return PeriodTimeResult(
            total_net_worked_seconds=total_net,
            total_gross_worked_seconds=total_gross,
            total_expected_seconds=total_expected,
            total_waiver_seconds=total_waiver,
            total_unapproved_extra_seconds=total_unapproved,
            total_extra_seconds=total_extra,
            total_missing_seconds=total_missing,
            final_balance_seconds=total_extra - total_missing,
            daily_results=daily_results,
            daily_expected_seconds=daily_expected,
            daily_is_holiday=daily_is_holiday,
            daily_waivers=daily_waivers,
            total_accounted_seconds=total_net,
            total_excess_seconds=total_excess,
            total_approved_excess_seconds=total_approved,
            daily_accounted_results=daily_accounted_results,
        )

    def _calculate_user_day(
        self,
        session: Session,
        user_id: int,
        day: date,
        refresh_excess: bool,
        reset_excess: bool = False,
    ) -> None:
        user = session.scalar(
            select(User)
            .options(selectinload(User.historical_schedules))
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
        )
        if user is None:
            return

        if reset_excess:
            self._reset_excess(session, user_id, day)

        timezone_local = ZoneInfo(settings.TIMEZONE)
        first = datetime.combine(day, time.min, tzinfo=timezone_local)
        last = first + timedelta(days=1)
        records = list((session.scalars(
            select(TimeRecord)
            .where(
                TimeRecord.user_id == user_id,
                TimeRecord.record_datetime >= first,
                TimeRecord.record_datetime < last,
                TimeRecord.deleted_at.is_(None),
                TimeRecord.is_ignored.is_(False),
            )
            .order_by(TimeRecord.record_datetime)
            .execution_options(populate_existing=True)
        )).all())
        adjustments = list((session.scalars(
            select(AdjustmentRequest).where(
                AdjustmentRequest.user_id == user_id,
                AdjustmentRequest.target_date == day,
                AdjustmentRequest.deleted_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )).all())
        holidays = list((session.scalars(
            select(Holiday).where(Holiday.date == day)
        )).all())
        period = time_calculation_service.calculate_period_time(
            start_date=day,
            end_date=day,
            records=records,
            adjustments=adjustments,
            holidays=holidays,
            historical_schedules=user.historical_schedules,
        )

        if not reset_excess and refresh_excess:
            adjustments, period = self._refresh_excess(
                session, user_id, day, records, holidays,
                user.historical_schedules, adjustments, period,
            )
        daily_summary_repository.upsert_sync(
            session, user_id, day, from_legacy_period(day, period)
        )

    async def recalculate_day(
        self, user_id: int, day: date, reset_excess: bool = False
    ) -> None:
        await self.calculate_day(
            user_id, day, refresh_excess=True, allow_closed=False, reset_excess=reset_excess
        )

    async def calculate_day(
        self,
        user_id: int,
        day: date,
        refresh_excess: bool,
        allow_closed: bool,
        reset_excess: bool = False,
    ) -> None:
        async with AsyncSessionLocal() as session:
            session.sync_session.info["skip_daily_summary_tracking"] = True
            async with session.begin():
                await session.run_sync(
                    lambda db: self.calculate_in_session(
                        db, user_id, day, refresh_excess, allow_closed, reset_excess
                    )
                )

    def calculate_in_session(
        self, session: Session, user_id: int, day: date,
        refresh_excess: bool = True, allow_closed: bool = False,
        reset_excess: bool = False,
    ) -> None:
        lock_payroll_periods(session, {(day.year, day.month)})
        if session.scalar(select(User.id).where(User.id == user_id)) is None:
            return
        if not allow_closed:
            closed_period = session.scalar(
                select(PayrollClosure.id).where(
                    PayrollClosure.year == day.year,
                    PayrollClosure.month == day.month,
                    PayrollClosure.is_closed.is_(True),
                    PayrollClosure.deleted_at.is_(None),
                ).limit(1)
            )
            if closed_period is not None:
                return
        table = DailySummary.__table__
        session.execute(
            insert(table).values(user_id=user_id, apuration_date=day)
            .on_conflict_do_nothing(constraint="uq_daily_summaries_user_date")
        )
        session.scalar(
            select(DailySummary.id).where(
                DailySummary.user_id == user_id, DailySummary.apuration_date == day,
            ).with_for_update()
        )
        self._calculate_user_day(
            session, user_id, day, refresh_excess, reset_excess=reset_excess
        )


daily_summary_service = DailySummaryService()
