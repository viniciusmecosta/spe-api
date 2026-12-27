from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from app.features.adjustments.adjustment_models import AdjustmentRequest
from app.features.time_records.time_record_models import TimeRecord
from app.shared.enums import (
    AdjustmentStatus,
    AdjustmentType,
    DayOfWeek,
    RecordType,
)
from app.shared.work_schedule_time import schedule_expected_seconds


@dataclass(frozen=True)
class WaiverTotal:
    amount_hours: float


def approved_waivers(adjustments: list[AdjustmentRequest], day: date) -> list[AdjustmentRequest]:
    return [
        adjustment for adjustment in adjustments
        if adjustment.target_date == day
        and adjustment.adjustment_type == AdjustmentType.WAIVER
        and adjustment.status == AdjustmentStatus.APPROVED
        and getattr(adjustment, "deleted_at", None) is None
    ]


def waiver_for_calculation(waivers: list[AdjustmentRequest]) -> AdjustmentRequest | WaiverTotal | None:
    if not waivers:
        return None
    if len(waivers) == 1:
        return waivers[0]
    return WaiverTotal(sum(waiver.amount_hours or 0 for waiver in waivers))


@dataclass
class DailyTimeResult:
    raw_worked_seconds: float
    waiver_seconds: float
    unapproved_extra_seconds: float
    net_worked_seconds: float
    gross_worked_seconds: float
    extra_seconds: float
    missing_seconds: float
    entries: list[str]
    exits: list[str]
    punches: list[str]
    punch_blocks: list[str]


@dataclass
class DailyAccountedResult:
    raw_seconds: float
    excess_work_seconds: float
    excess_lunch_seconds: float
    early_return_seconds: float
    total_excess_seconds: float
    approved_seconds: float
    accounted_seconds: float
    has_schedule: bool
    has_lunch_rule: bool
    has_composition: bool = True


@dataclass
class PeriodTimeResult:
    total_net_worked_seconds: float
    total_gross_worked_seconds: float
    total_expected_seconds: float
    total_waiver_seconds: float
    total_unapproved_extra_seconds: float
    total_extra_seconds: float
    total_missing_seconds: float
    final_balance_seconds: float
    daily_results: dict[date, DailyTimeResult]
    daily_expected_seconds: dict[date, float]
    daily_is_holiday: dict[date, bool]
    daily_waivers: dict[date, AdjustmentRequest | None]
    total_accounted_seconds: float = 0.0
    total_excess_seconds: float = 0.0
    total_approved_excess_seconds: float = 0.0
    daily_accounted_results: dict[date, DailyAccountedResult] = field(default_factory=dict)


class _DailyProcessState:
    def __init__(self):
        self.entries: list[str] = []
        self.exits: list[str] = []
        self.punches: list[str] = []
        self.punch_blocks: list[str] = []
        self.worked_seconds: float = 0.0
        self.entry_time: datetime | None = None

    def handle_record(self, rec: TimeRecord):
        time_str = rec.record_datetime.strftime("%H:%M")
        is_entry = rec.record_type == RecordType.ENTRY

        self.punches.append(f"{time_str} {'(E)' if is_entry else '(S)'}")

        if is_entry:
            self._handle_entry(rec, time_str)
        else:
            self._handle_exit(rec, time_str)

    def _handle_entry(self, rec: TimeRecord, time_str: str):
        self.entries.append(time_str)
        if self.entry_time is not None:
            self.punch_blocks.append(f"{self.entry_time.strftime('%H:%M')} - --:--")
        self.entry_time = rec.record_datetime.replace(second=0, microsecond=0)

    def _handle_exit(self, rec: TimeRecord, time_str: str):
        self.exits.append(time_str)
        if self.entry_time is None:
            self.punch_blocks.append(f"--:-- - {time_str}")
            return

        delta = rec.record_datetime.replace(second=0, microsecond=0) - self.entry_time
        seconds = delta.total_seconds()

        if seconds <= 86400:
            self.worked_seconds += seconds

        self.punch_blocks.append(f"{self.entry_time.strftime('%H:%M')} - {time_str}")
        self.entry_time = None


class TimeCalculationService:
    def calculate_daily_time(
            self,
            day_records: list[TimeRecord],
            expected_seconds: float,
            waiver_adj: AdjustmentRequest | WaiverTotal | None = None,
            extra_time_adjs: list[AdjustmentRequest] | None = None,
            is_excused: bool = False,
            has_schedule: bool = True,
            unapproved_excess_seconds: float = 0.0
    ) -> DailyTimeResult:

        raw_worked_seconds, entries, exits, punches, blocks = self._process_records(day_records)

        waiver_seconds = self._calculate_waiver(
            waiver_adj, is_excused
        )

        adjusted_worked_seconds = raw_worked_seconds + waiver_seconds

        legacy_unapproved = self._calculate_unapproved_extra(
            extra_time_adjs or [], adjusted_worked_seconds
        )
        unapproved_extra_seconds = min(adjusted_worked_seconds, legacy_unapproved + unapproved_excess_seconds)

        net_worked_seconds = max(0.0, adjusted_worked_seconds - unapproved_extra_seconds)

        gross_worked_seconds = adjusted_worked_seconds

        extra_seconds = 0.0
        missing_seconds = 0.0

        if has_schedule:
            balance = net_worked_seconds - expected_seconds
            extra_seconds = balance if balance > 0 else 0.0
            missing_seconds = abs(balance) if balance < 0 else 0.0

        return DailyTimeResult(
            raw_worked_seconds=gross_worked_seconds,
            waiver_seconds=waiver_seconds,
            unapproved_extra_seconds=unapproved_extra_seconds,
            net_worked_seconds=net_worked_seconds,
            gross_worked_seconds=gross_worked_seconds,
            extra_seconds=extra_seconds,
            missing_seconds=missing_seconds,
            entries=entries,
            exits=exits,
            punches=punches,
            punch_blocks=blocks
        )

    def _process_records(self, day_records: list[TimeRecord]):
        state = _DailyProcessState()

        for rec in day_records:
            state.handle_record(rec)

        if state.entry_time is not None:
            state.punch_blocks.append(f"{state.entry_time.strftime('%H:%M')} - --:--")

        return state.worked_seconds, state.entries, state.exits, state.punches, state.punch_blocks

    def _calculate_waiver(
            self,
            waiver_adj: AdjustmentRequest | WaiverTotal | None,
            is_excused: bool
    ) -> float:
        if not (is_excused or waiver_adj):
            return 0.0

        amount = getattr(waiver_adj, 'amount_hours', None) if waiver_adj else None
        if isinstance(amount, (int, float)) and amount > 0:
            return round((amount * 3600.0) / 60.0) * 60.0

        return 0.0

    def _calculate_unapproved_extra(
            self,
            extra_time_adjs: list[AdjustmentRequest],
            worked_seconds: float
    ) -> float:
        unapproved_extra_seconds = 0.0

        for adj in extra_time_adjs:
            if getattr(adj, 'status', None) not in [AdjustmentStatus.PENDING, AdjustmentStatus.REJECTED]:
                continue
            amount = getattr(adj, 'amount_hours', None)
            if not isinstance(amount, (int, float)):
                continue
            if amount > 24:
                raw_sec = (amount / 60.0) * 3600.0
            else:
                raw_sec = amount * 3600.0
            unapproved_extra_seconds += round(raw_sec / 60.0) * 60.0

        if unapproved_extra_seconds > worked_seconds:
            return worked_seconds

        return unapproved_extra_seconds

    def _compute_raw_seconds(self, sorted_records: list[TimeRecord]) -> float:
        raw_seconds = 0.0
        current_entry_dt: datetime | None = None
        for rec in sorted_records:
            rec_dt = rec.record_datetime.replace(second=0, microsecond=0)
            if rec.record_type == RecordType.ENTRY:
                current_entry_dt = rec_dt
            elif rec.record_type == RecordType.EXIT and current_entry_dt is not None:
                delta = (rec_dt - current_entry_dt).total_seconds()
                if 0 <= delta <= 86400:
                    raw_seconds += delta
                current_entry_dt = None
        return raw_seconds

    def _time_to_seconds(self, t: Any) -> int:
        if isinstance(t, str):
            parts = [int(x) for x in t.split(":")[:2]]
            return parts[0] * 3600 + parts[1] * 60
        return t.hour * 3600 + t.minute * 60

    def _compute_lunch_metrics(self, sorted_records: list[TimeRecord], schedule: Any | None) -> tuple[bool, float, float]:
        if not schedule or not getattr(schedule, 'exit_1', None) or not getattr(schedule, 'entry_2', None):
            return False, 0.0, 0.0

        t1_secs = self._time_to_seconds(schedule.exit_1)
        t2_secs = self._time_to_seconds(schedule.entry_2)
        almoco_estipulado = float(t2_secs - t1_secs)

        candidate_pairs = []
        for i, r in enumerate(sorted_records):
            if r.record_type == RecordType.EXIT:
                nxt = next((e for e in sorted_records[i + 1:] if e.record_type == RecordType.ENTRY), None)
                if nxt:
                    candidate_pairs.append((r, nxt))

        if not candidate_pairs:
            return True, 0.0, 0.0

        def distance_to_sched(pair):
            exit_time = pair[0].record_datetime.time()
            return abs(self._time_to_seconds(exit_time) - t1_secs)

        best_exit, best_entry = min(candidate_pairs, key=distance_to_sched)
        exit_dt = best_exit.record_datetime.replace(second=0, microsecond=0)
        entry_dt = best_entry.record_datetime.replace(second=0, microsecond=0)
        almoco_real = max(0.0, (entry_dt - exit_dt).total_seconds())

        excess_lunch = max(0.0, almoco_real - almoco_estipulado)
        early_return = max(0.0, almoco_estipulado - almoco_real)
        return True, excess_lunch, early_return

    def _compute_accounted_approval(
        self, raw_seconds: float, total_excess: float, expected_seconds: float,
        daily_excess_adj: AdjustmentRequest | None, is_enabled: bool = True
    ) -> tuple[float, float]:
        if not is_enabled:
            return 0.0, raw_seconds

        if total_excess <= 0.0:
            return 0.0, min(raw_seconds, expected_seconds)

        if daily_excess_adj and daily_excess_adj.status == AdjustmentStatus.APPROVED:
            if daily_excess_adj.approved_amount_hours is None:
                approved = total_excess
            else:
                approved_seconds_raw = daily_excess_adj.approved_amount_hours * 3600.0
                approved = min(total_excess, max(0.0, round(approved_seconds_raw / 60.0) * 60.0))
            unapproved = total_excess - approved
            accounted = max(0.0, raw_seconds - unapproved)
            return approved, accounted

        accounted = max(0.0, raw_seconds - total_excess)
        return 0.0, accounted

    def calculate_accounted_time(
            self,
            day_records: list[TimeRecord],
            schedule: Any | None,
            daily_excess_adj: AdjustmentRequest | None = None,
            waiver_adj: AdjustmentRequest | WaiverTotal | None = None,
            extra_time_adjs: list[AdjustmentRequest] | None = None,
    ) -> DailyAccountedResult:
        valid_records = [
            r for r in day_records
            if not getattr(r, 'is_ignored', False) and getattr(r, 'deleted_at', None) is None
        ]
        sorted_records = sorted(valid_records, key=lambda x: x.record_datetime)
        raw_seconds = self._compute_raw_seconds(sorted_records)

        waiver_seconds = self._calculate_waiver(waiver_adj, is_excused=bool(waiver_adj))
        adjusted_seconds = raw_seconds + waiver_seconds

        legacy_unapproved = self._calculate_unapproved_extra(extra_time_adjs or [], adjusted_seconds)

        has_schedule = schedule is not None
        has_lunch_rule, excess_lunch, early_return = self._compute_lunch_metrics(sorted_records, schedule)

        expected_seconds = schedule_expected_seconds(schedule)
        has_legacy_extra = any(extra_time_adjs or [])
        is_enabled = bool(has_schedule and getattr(schedule, 'is_daily_excess_enabled', False) and not has_legacy_extra)

        excess_work = max(0.0, adjusted_seconds - expected_seconds) if has_schedule else 0.0
        total_excess = max(excess_work, early_return) if (has_schedule and is_enabled) else 0.0

        approved_seconds, accounted_seconds = self._compute_accounted_approval(
            adjusted_seconds, total_excess, expected_seconds, daily_excess_adj, is_enabled
        )

        if not is_enabled:
            accounted_seconds = max(0.0, accounted_seconds - legacy_unapproved)

        return DailyAccountedResult(
            raw_seconds=raw_seconds,
            excess_work_seconds=excess_work,
            excess_lunch_seconds=excess_lunch,
            early_return_seconds=early_return,
            total_excess_seconds=total_excess,
            approved_seconds=approved_seconds,
            accounted_seconds=accounted_seconds,
            has_schedule=has_schedule,
            has_lunch_rule=has_lunch_rule
        )

    def calculate_period_time(
            self,
            start_date: date,
            end_date: date,
            records: list[TimeRecord],
            adjustments: list[AdjustmentRequest],
            holidays: list,
            historical_schedules: list,
            daily_excess_adjs: list[AdjustmentRequest] | None = None,
    ) -> PeriodTimeResult:

        has_schedule = bool(historical_schedules)
        total_net = 0.0
        total_gross = 0.0
        total_expected = 0.0
        total_waiver = 0.0
        total_unapproved = 0.0
        total_extra = 0.0
        total_missing = 0.0
        total_accounted = 0.0
        total_excess = 0.0
        total_approved_excess = 0.0

        daily_results = {}
        daily_expected = {}
        daily_is_holiday = {}
        daily_waivers = {}
        daily_accounted_results = {}

        current_date = start_date
        while current_date <= end_date:
            day_records = [r for r in records if r.record_datetime.date() == current_date]
            day_records.sort(key=lambda x: x.record_datetime)

            is_holiday = any(h.date == current_date for h in holidays)
            daily_is_holiday[current_date] = is_holiday

            day_expected_seconds = 0.0
            schedule = None
            if not is_holiday and has_schedule:
                target_day = DayOfWeek.from_date(current_date)
                valid_schedules = [
                    s for s in historical_schedules
                    if s.valid_from <= current_date and (s.valid_until is None or s.valid_until >= current_date)
                ]
                schedule = next((s for s in valid_schedules if s.day_of_week == target_day.value), None)
                if schedule:
                    day_expected_seconds = schedule_expected_seconds(schedule)

            daily_expected[current_date] = day_expected_seconds
            total_expected += day_expected_seconds

            waivers = approved_waivers(adjustments, current_date)
            abono = waivers[0] if waivers else None
            waiver_value = waiver_for_calculation(waivers)

            daily_waivers[current_date] = abono

            day_extra_time_adjs = [adj for adj in adjustments if
                                     adj.target_date == current_date and
                                     adj.adjustment_type == AdjustmentType.EXTRA_TIME and
                                     getattr(adj, 'deleted_at', None) is None]

            day_excess = next((adj for adj in (daily_excess_adjs or adjustments or []) if
                               adj.target_date == current_date and
                               adj.adjustment_type == AdjustmentType.DAILY_EXCESS and
                               getattr(adj, 'deleted_at', None) is None), None)
            accounted_res = self.calculate_accounted_time(
                day_records=day_records,
                schedule=schedule,
                daily_excess_adj=day_excess,
                waiver_adj=waiver_value,
                extra_time_adjs=day_extra_time_adjs,
            )
            daily_accounted_results[current_date] = accounted_res
            unapproved_excess = accounted_res.total_excess_seconds - accounted_res.approved_seconds

            daily_result = self.calculate_daily_time(
                day_records=day_records,
                expected_seconds=day_expected_seconds,
                waiver_adj=waiver_value,
                extra_time_adjs=day_extra_time_adjs,
                is_excused=bool(abono),
                has_schedule=has_schedule,
                unapproved_excess_seconds=unapproved_excess
            )

            daily_results[current_date] = daily_result

            total_net += daily_result.net_worked_seconds
            total_gross += daily_result.gross_worked_seconds
            total_waiver += daily_result.waiver_seconds
            total_unapproved += daily_result.unapproved_extra_seconds
            total_extra += daily_result.extra_seconds
            total_missing += daily_result.missing_seconds

            total_accounted += accounted_res.accounted_seconds
            total_excess += accounted_res.total_excess_seconds
            total_approved_excess += accounted_res.approved_seconds

            current_date += timedelta(days=1)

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
            total_accounted_seconds=total_accounted,
            total_excess_seconds=total_excess,
            total_approved_excess_seconds=total_approved_excess,
            daily_accounted_results=daily_accounted_results,
        )


time_calculation_service = TimeCalculationService()
