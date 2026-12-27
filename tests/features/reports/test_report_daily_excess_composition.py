from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.features.daily_summaries.daily_summary_service import DailySummaryService
from app.features.reports.report_response_builder import ReportResponseBuilder
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType
from app.shared.time_calculation_service import (
    DailyAccountedResult,
    PeriodTimeResult,
    TimeCalculationService,
)

TARGET_DATE = date(2026, 12, 7)  # Segunda-feira


def _make_schedule():
    return SimpleNamespace(
        day_of_week=TARGET_DATE.weekday(),
        valid_from=date(2026, 1, 1),
        valid_until=None,
        entry_1=time(8, 0),
        exit_1=time(12, 0),
        entry_2=time(13, 0),
        exit_2=time(17, 0),
        daily_minutes=480,
        is_daily_excess_enabled=True,
    )


def _make_user(schedule):
    return SimpleNamespace(id=1, name="Alice", historical_schedules=[schedule])


def _make_records():
    punches = [
        (1, time(8, 0), RecordType.ENTRY),
        (2, time(12, 0), RecordType.EXIT),
        (3, time(12, 50), RecordType.ENTRY),
        (4, time(17, 30), RecordType.EXIT),
    ]
    return [
        SimpleNamespace(
            id=rec_id,
            short_id=f"R{rec_id}",
            user_id=1,
            record_datetime=datetime.combine(TARGET_DATE, rec_time),
            record_type=rec_type,
            ip_address=None,
            device_name=None,
            biometric_id=None,
            editor_name=None,
            edit_justification=None,
            original_record_id=None,
            is_ignored=False,
            deleted_at=None,
        )
        for rec_id, rec_time, rec_type in punches
    ]


def _make_daily_excess_adj(
    *,
    adj_id: int = 10,
    status: AdjustmentStatus = AdjustmentStatus.PENDING,
    amount_minutes: int | None = 40,
    approved_amount_minutes: int | None = None,
    work_excess_minutes: int | None = 30,
    early_return_minutes: int | None = 10,
    reason_text: str | None = (
        "Excedente automático detectado: 30min de jornada excedente, "
        "10min de almoço adiantado"
    ),
):
    return SimpleNamespace(
        id=adj_id,
        user_id=1,
        adjustment_type=AdjustmentType.DAILY_EXCESS,
        record_type=None,
        target_date=TARGET_DATE,
        time=None,
        status=status,
        amount_minutes=amount_minutes,
        amount_hours=(amount_minutes / 60 if amount_minutes is not None else None),
        approved_amount_minutes=approved_amount_minutes,
        approved_amount_hours=(
            approved_amount_minutes / 60 if approved_amount_minutes is not None else None
        ),
        work_excess_minutes=work_excess_minutes,
        early_return_minutes=early_return_minutes,
        reason_text=reason_text,
        manager_id=None,
        manager_comment=None,
        created_at=None,
        reviewed_at=None,
        deleted_at=None,
    )


def _make_summary_row(
    *,
    excess_minutes: Decimal = Decimal(40),
    work_excess_minutes: Decimal = Decimal(30),
    early_return_minutes: Decimal = Decimal(10),
    authorized_excess_minutes: Decimal = Decimal(0),
):
    return SimpleNamespace(
        worked_minutes=Decimal(520),
        accounted_minutes=Decimal(480) + authorized_excess_minutes,
        expected_minutes=Decimal(480),
        excess_minutes=excess_minutes,
        work_excess_minutes=work_excess_minutes,
        early_return_minutes=early_return_minutes,
        authorized_excess_minutes=authorized_excess_minutes,
        missing_minutes=Decimal(0),
        waiver_minutes=Decimal(0),
    )


def _period_from_summary_row(summary_row, records, adjustments, schedule):
    summary_svc = DailySummaryService()
    daily_res, accounted_res, expected, is_holiday, waiver, totals = (
        summary_svc._build_period_day(
            current=TARGET_DATE,
            row=summary_row,
            day_records=records,
            day_adjustments=adjustments,
            holiday_days=set(),
            historical_schedules=[schedule],
        )
    )
    net, gross, exp, wv, unapp, extra, missing, total_exc, app_exc = totals
    return PeriodTimeResult(
        total_net_worked_seconds=net,
        total_gross_worked_seconds=gross,
        total_expected_seconds=exp,
        total_waiver_seconds=wv,
        total_unapproved_extra_seconds=unapp,
        total_extra_seconds=extra,
        total_missing_seconds=missing,
        final_balance_seconds=extra - missing,
        daily_results={TARGET_DATE: daily_res},
        daily_expected_seconds={TARGET_DATE: expected},
        daily_is_holiday={TARGET_DATE: is_holiday},
        daily_waivers={TARGET_DATE: waiver},
        total_accounted_seconds=accounted_res.accounted_seconds,
        total_excess_seconds=total_exc,
        total_approved_excess_seconds=app_exc,
        daily_accounted_results={TARGET_DATE: accounted_res},
    )


def _assert_composition(info, *, total_m, total_t, work_m, work_t, early_m, early_t):
    assert info is not None
    assert info.total_minutes == total_m
    assert info.total_time == total_t
    assert info.work_excess_minutes == work_m
    assert info.work_excess_time == work_t
    assert info.early_return_minutes == early_m
    assert info.early_return_time == early_t


@pytest.mark.parametrize("source", ["in_memory", "saved_summary"])
@pytest.mark.parametrize("partial_approved", [False, True])
def test_integrated_history_and_daily_report_composition(source, partial_approved):
    schedule = _make_schedule()
    user = _make_user(schedule)
    records = _make_records()
    adj = _make_daily_excess_adj(
        status=AdjustmentStatus.APPROVED if partial_approved else AdjustmentStatus.PENDING,
        approved_amount_minutes=30 if partial_approved else None,
    )

    if source == "in_memory":
        period_result = TimeCalculationService().calculate_period_time(
            start_date=TARGET_DATE,
            end_date=TARGET_DATE,
            records=records,
            adjustments=[adj],
            holidays=[],
            historical_schedules=[schedule],
        )
    else:
        row = _make_summary_row(
            authorized_excess_minutes=Decimal(30) if partial_approved else Decimal(0),
        )
        period_result = _period_from_summary_row(row, records, [adj], schedule)

    builder = ReportResponseBuilder()
    history_days = builder.build_history_days(
        start_date=TARGET_DATE,
        end_date=TARGET_DATE,
        today_date=TARGET_DATE,
        records=records,
        holidays=[],
        anomalies=[],
        period_result=period_result,
        is_manager=True,
        user=user,
        all_adjustments=[adj],
    )
    daily_items, _, _ = builder.build_advanced_daily_details(
        start_date=TARGET_DATE,
        end_date=TARGET_DATE,
        today_date=TARGET_DATE,
        all_records=records,
        holidays=[],
        period_result=period_result,
        has_schedule=True,
        is_maintainer=True,
        user=user,
        all_adjustments=[adj],
    )

    history_day = history_days[0]
    daily_item = daily_items[0]

    assert history_day.excess == history_day.daily_excess
    assert daily_item.excess == daily_item.daily_excess

    for info in (history_day.excess, history_day.daily_excess, daily_item.excess, daily_item.daily_excess):
        _assert_composition(
            info,
            total_m=40,
            total_t="00:40",
            work_m=30,
            work_t="00:30",
            early_m=10,
            early_t="00:10",
        )
        if partial_approved:
            assert info.approved_minutes == 30
            assert info.approved_time == "00:30"
            assert info.blocked_minutes == 10
            assert info.blocked_time == "00:10"
            assert info.unapproved_minutes == 10
            assert info.unapproved_time == "00:10"
        else:
            assert info.approved_minutes == 0
            assert info.blocked_minutes == 40
            assert info.unapproved_minutes == 40


def test_only_work_excess_only_early_return_and_zero():
    builder = ReportResponseBuilder()

    only_work = DailyAccountedResult(
        raw_seconds=520 * 60,
        excess_work_seconds=40 * 60,
        excess_lunch_seconds=0.0,
        early_return_seconds=0.0,
        total_excess_seconds=40 * 60,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    _assert_composition(
        builder._build_daily_excess_info(only_work, True, "PENDING", 1),
        total_m=40,
        total_t="00:40",
        work_m=40,
        work_t="00:40",
        early_m=0,
        early_t="00:00",
    )

    only_early = DailyAccountedResult(
        raw_seconds=480 * 60,
        excess_work_seconds=0.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=30 * 60,
        total_excess_seconds=30 * 60,
        approved_seconds=0.0,
        accounted_seconds=450 * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    _assert_composition(
        builder._build_daily_excess_info(only_early, True, "PENDING", 2),
        total_m=30,
        total_t="00:30",
        work_m=0,
        work_t="00:00",
        early_m=30,
        early_t="00:30",
    )

    zero = DailyAccountedResult(
        raw_seconds=480 * 60,
        excess_work_seconds=0.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=0.0,
        total_excess_seconds=0.0,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    _assert_composition(
        builder._build_daily_excess_info(zero, True, "PENDING", 3),
        total_m=0,
        total_t="00:00",
        work_m=0,
        work_t="00:00",
        early_m=0,
        early_t="00:00",
    )


def test_residual_seconds_and_half_minute_ties_sum_to_total():
    builder = ReportResponseBuilder()
    # 29.5m de jornada + 10.5m de almoço adiantado = 40.0m total
    # ROUND_HALF_UP em cada parcela daria 30 + 11 = 41 (ERRADO)
    accounted_res = DailyAccountedResult(
        raw_seconds=520 * 60,
        excess_work_seconds=29.5 * 60,
        excess_lunch_seconds=0.0,
        early_return_seconds=10.5 * 60,
        total_excess_seconds=40 * 60,
        approved_seconds=10.5 * 60,
        accounted_seconds=(480 + 10.5) * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    info = builder._build_daily_excess_info(accounted_res, True, "APPROVED", 99)

    assert info is not None
    assert info.total_minutes == 40
    assert info.work_excess_minutes + info.early_return_minutes == info.total_minutes
    assert info.early_return_minutes == 11
    assert info.work_excess_minutes == 29
    assert info.work_excess_time == "00:29"
    assert info.early_return_time == "00:11"
    assert info.approved_minutes == 11
    assert info.unapproved_minutes == 29
    assert info.blocked_minutes == 29
    assert info.approved_minutes + info.unapproved_minutes == info.total_minutes


def test_legacy_summary_zero_zero_uses_structured_adj_columns_over_text():
    schedule = _make_schedule()
    user = _make_user(schedule)
    records = _make_records()
    legacy_row = _make_summary_row(
        excess_minutes=Decimal(40),
        work_excess_minutes=Decimal(0),
        early_return_minutes=Decimal(0),
    )
    adj = _make_daily_excess_adj(
        amount_minutes=40,
        work_excess_minutes=25,
        early_return_minutes=15,
        reason_text=(
            "Excedente automático detectado: 30min de jornada excedente, "
            "10min de almoço adiantado"
        ),
    )
    period_result = _period_from_summary_row(legacy_row, records, [adj], schedule)
    assert period_result.daily_accounted_results[TARGET_DATE].has_composition is False

    builder = ReportResponseBuilder()
    history_day = builder.build_history_days(
        TARGET_DATE, TARGET_DATE, TARGET_DATE, records, [], [], period_result, True, user, [adj]
    )[0]
    daily_item = builder.build_advanced_daily_details(
        TARGET_DATE, TARGET_DATE, TARGET_DATE, records, [], period_result, True, True, user, [adj]
    )[0][0]

    for info in (history_day.daily_excess, daily_item.daily_excess):
        _assert_composition(
            info,
            total_m=40,
            total_t="00:40",
            work_m=25,
            work_t="00:25",
            early_m=15,
            early_t="00:15",
        )


@pytest.mark.parametrize(
    ("reason_text", "expected_work", "expected_early"),
    [
        (
            "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado",
            30,
            10,
        ),
        (
            "Excedente automático detectado: 40min de jornada excedente",
            40,
            0,
        ),
        (
            "Excedente automático detectado: 40min de almoço adiantado",
            0,
            40,
        ),
        (
            "Excedente automático detectado: 20min de jornada excedente, 10min de almoço adiantado",
            0,
            0,
        ),
        (
            "Texto livre sem composição válida",
            0,
            0,
        ),
    ],
)
def test_legacy_summary_zero_zero_reason_text_fallback_and_ambiguous(
    reason_text, expected_work, expected_early
):
    schedule = _make_schedule()
    user = _make_user(schedule)
    records = _make_records()
    legacy_row = _make_summary_row(
        excess_minutes=Decimal(40),
        work_excess_minutes=Decimal(0),
        early_return_minutes=Decimal(0),
    )
    adj = _make_daily_excess_adj(
        amount_minutes=40,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text=reason_text,
    )
    period_result = _period_from_summary_row(legacy_row, records, [adj], schedule)
    builder = ReportResponseBuilder()
    history_day = builder.build_history_days(
        TARGET_DATE, TARGET_DATE, TARGET_DATE, records, [], [], period_result, True, user, [adj]
    )[0]

    _assert_composition(
        history_day.daily_excess,
        total_m=40,
        total_t="00:40",
        work_m=expected_work,
        work_t=f"00:{expected_work:02d}",
        early_m=expected_early,
        early_t=f"00:{expected_early:02d}",
    )


def test_legacy_summary_zero_zero_without_adjustment_returns_zeros():
    schedule = _make_schedule()
    user = _make_user(schedule)
    records = _make_records()
    legacy_row = _make_summary_row(
        excess_minutes=Decimal(40),
        work_excess_minutes=Decimal(0),
        early_return_minutes=Decimal(0),
    )
    period_result = _period_from_summary_row(legacy_row, records, [], schedule)
    builder = ReportResponseBuilder()
    history_day = builder.build_history_days(
        TARGET_DATE, TARGET_DATE, TARGET_DATE, records, [], [], period_result, True, user, []
    )[0]

    _assert_composition(
        history_day.daily_excess,
        total_m=40,
        total_t="00:40",
        work_m=0,
        work_t="00:00",
        early_m=0,
        early_t="00:00",
    )


def test_build_daily_excess_info_four_args_backward_compatible():
    builder = ReportResponseBuilder()
    accounted_res = DailyAccountedResult(
        raw_seconds=520 * 60,
        excess_work_seconds=30 * 60,
        excess_lunch_seconds=0.0,
        early_return_seconds=10 * 60,
        total_excess_seconds=40 * 60,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    info = builder._build_daily_excess_info(accounted_res, True, "PENDING", 7)

    _assert_composition(
        info,
        total_m=40,
        total_t="00:40",
        work_m=30,
        work_t="00:30",
        early_m=10,
        early_t="00:10",
    )
    assert info.has_excess is True
    assert info.status == "PENDING"
    assert info.daily_excess_id == 7
    assert info.total_hours == round(40 * 60 / 3600.0, 2)
    assert info.blocked_hours == info.unapproved_hours


def test_canonical_total_prefers_adj_within_tolerance_and_falls_back_when_divergent():
    builder = ReportResponseBuilder()
    accounted_res = DailyAccountedResult(
        raw_seconds=520 * 60,
        excess_work_seconds=30 * 60,
        excess_lunch_seconds=0.0,
        early_return_seconds=10.4 * 60,
        total_excess_seconds=40.4 * 60,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
    )
    adj_within = _make_daily_excess_adj(amount_minutes=41)
    info_within = builder._build_daily_excess_info(
        accounted_res, True, "PENDING", 10, daily_excess_adj=adj_within
    )
    assert info_within is not None
    assert info_within.total_minutes == 41
    assert info_within.total_time == "00:41"
    assert info_within.work_excess_minutes + info_within.early_return_minutes == 41

    adj_divergent = _make_daily_excess_adj(amount_minutes=50)
    info_divergent = builder._build_daily_excess_info(
        accounted_res, True, "PENDING", 10, daily_excess_adj=adj_divergent
    )
    assert info_divergent is not None
    assert info_divergent.total_minutes == 40
    assert info_divergent.total_time == "00:40"
    assert info_divergent.work_excess_minutes + info_divergent.early_return_minutes == 40

    zero_total_res = DailyAccountedResult(
        raw_seconds=480 * 60,
        excess_work_seconds=0.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=0.0,
        total_excess_seconds=0.0,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
        has_composition=False,
    )
    adj_positive = _make_daily_excess_adj(
        amount_minutes=40,
        work_excess_minutes=30,
        early_return_minutes=10,
    )
    info_zero_sec = builder._build_daily_excess_info(
        zero_total_res, True, "PENDING", 10, daily_excess_adj=adj_positive
    )
    _assert_composition(
        info_zero_sec,
        total_m=40,
        total_t="00:40",
        work_m=30,
        work_t="00:30",
        early_m=10,
        early_t="00:10",
    )


def test_zero_total_seconds_with_has_composition_true_uses_adj_not_fabricated_work():
    builder = ReportResponseBuilder()
    zero_total_with_comp = DailyAccountedResult(
        raw_seconds=480 * 60,
        excess_work_seconds=0.0,
        excess_lunch_seconds=0.0,
        early_return_seconds=0.0,
        total_excess_seconds=0.0,
        approved_seconds=0.0,
        accounted_seconds=480 * 60,
        has_schedule=True,
        has_lunch_rule=True,
        has_composition=True,
    )

    adj_early_only = _make_daily_excess_adj(
        amount_minutes=40,
        work_excess_minutes=0,
        early_return_minutes=40,
        reason_text="Excedente automático detectado: 40min de almoço adiantado",
    )
    info_early = builder._build_daily_excess_info(
        zero_total_with_comp, True, "PENDING", 10, daily_excess_adj=adj_early_only
    )
    _assert_composition(
        info_early,
        total_m=40,
        total_t="00:40",
        work_m=0,
        work_t="00:00",
        early_m=40,
        early_t="00:40",
    )

    adj_ambiguous = _make_daily_excess_adj(
        amount_minutes=40,
        work_excess_minutes=None,
        early_return_minutes=None,
        reason_text="Motivo livre ambíguo sem composição",
    )
    info_ambiguous = builder._build_daily_excess_info(
        zero_total_with_comp, True, "PENDING", 11, daily_excess_adj=adj_ambiguous
    )
    _assert_composition(
        info_ambiguous,
        total_m=40,
        total_t="00:40",
        work_m=0,
        work_t="00:00",
        early_m=0,
        early_t="00:00",
    )
