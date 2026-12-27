from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from app.shared.daily_excess_composition import (
    DailyExcessDecimalComposition,
    DailyExcessMinutesComposition,
    build_daily_excess_reason_text,
    format_minutes_hhmm,
    is_valid_structured_decimal,
    is_valid_structured_minutes,
    parse_daily_excess_reason_text,
    resolve_daily_excess_composition,
    seconds_to_minutes,
    split_excess_decimal,
    split_excess_minutes,
)


class TestDataclasses:
    def test_minutes_composition_is_frozen(self):
        comp = DailyExcessMinutesComposition(
            total_minutes=40,
            work_excess_minutes=30,
            early_return_minutes=10,
        )
        with pytest.raises(FrozenInstanceError):
            comp.total_minutes = 50  # type: ignore[misc]

    def test_decimal_composition_is_frozen(self):
        comp = DailyExcessDecimalComposition(
            excess_minutes=Decimal("40.000000"),
            work_excess_minutes=Decimal("30.000000"),
            early_return_minutes=Decimal("10.000000"),
        )
        with pytest.raises(FrozenInstanceError):
            comp.excess_minutes = Decimal("50.000000")  # type: ignore[misc]


class TestSecondsToMinutes:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [
            (-100, 0),
            (-0.1, 0),
            (0, 0),
            (3, 0),
            (29, 0),
            (30, 1),  # 0.5m -> ROUND_HALF_UP -> 1
            (31, 1),
            (90, 2),  # 1.5m -> ROUND_HALF_UP -> 2
            (150, 3),  # 2.5m -> ROUND_HALF_UP -> 3
            (1770, 30),  # 29.5m -> 30
            (630, 11),  # 10.5m -> 11
            (Decimal(30), 1),
            (Decimal("89.999"), 1),
            (Decimal("90.0"), 2),
        ],
    )
    def test_round_half_up_and_clamping(self, seconds, expected):
        assert seconds_to_minutes(seconds) == expected


class TestFormatMinutesHhmm:
    @pytest.mark.parametrize(
        ("minutes", "expected"),
        [
            (-15, "00:00"),
            (0, "00:00"),
            (10, "00:10"),
            (30, "00:30"),
            (60, "01:00"),
            (125, "02:05"),
            (1440, "24:00"),
        ],
    )
    def test_format_minutes_hhmm(self, minutes, expected):
        assert format_minutes_hhmm(minutes) == expected


class TestSplitExcessMinutes:
    def test_classic_40min_split(self):
        comp = split_excess_minutes(2400, 600)
        assert comp == DailyExcessMinutesComposition(40, 30, 10)
        assert comp.work_excess_minutes + comp.early_return_minutes == comp.total_minutes

    def test_work_only_40min(self):
        comp = split_excess_minutes(2400, 0)
        assert comp == DailyExcessMinutesComposition(40, 40, 0)

    def test_early_only_40min(self):
        comp = split_excess_minutes(2400, 2400)
        assert comp == DailyExcessMinutesComposition(40, 0, 40)

    def test_zero_and_negative_totals(self):
        assert split_excess_minutes(0, 0) == DailyExcessMinutesComposition(0, 0, 0)
        assert split_excess_minutes(-120, 60) == DailyExcessMinutesComposition(0, 0, 0)
        assert split_excess_minutes(0, 600) == DailyExcessMinutesComposition(0, 0, 0)

    def test_early_return_greater_than_total_is_clamped(self):
        comp = split_excess_minutes(600, 1200)
        assert comp == DailyExcessMinutesComposition(10, 0, 10)

    def test_negative_early_return_is_clamped_to_zero(self):
        comp = split_excess_minutes(600, -300)
        assert comp == DailyExcessMinutesComposition(10, 10, 0)

    def test_half_minute_split_never_sums_independently(self):
        # 29.5m (1770s) jornada + 10.5m (630s) almoço = 40m (2400s)
        # Arredondamento independente daria 30 + 11 = 41 != 40!
        comp = split_excess_minutes(2400, 630)
        assert comp == DailyExcessMinutesComposition(40, 29, 11)
        assert comp.work_excess_minutes + comp.early_return_minutes == comp.total_minutes

    @pytest.mark.parametrize(
        ("total_s", "early_s", "expected"),
        [
            (3, 3, DailyExcessMinutesComposition(0, 0, 0)),
            (29, 29, DailyExcessMinutesComposition(0, 0, 0)),
            (30, 30, DailyExcessMinutesComposition(1, 0, 1)),
            (30, 15, DailyExcessMinutesComposition(1, 1, 0)),
            (31, 0, DailyExcessMinutesComposition(1, 1, 0)),
            (90, 30, DailyExcessMinutesComposition(2, 1, 1)),
            (150, 90, DailyExcessMinutesComposition(3, 1, 2)),
            (1770, 630, DailyExcessMinutesComposition(30, 19, 11)),
        ],
    )
    def test_residual_seconds_invariant(self, total_s, early_s, expected):
        comp = split_excess_minutes(total_s, early_s)
        assert comp == expected
        assert comp.work_excess_minutes >= 0
        assert comp.early_return_minutes >= 0
        assert comp.work_excess_minutes + comp.early_return_minutes == comp.total_minutes

    def test_canonical_total_minutes_override(self):
        comp = split_excess_minutes(2400, 630, canonical_total_minutes=39)
        assert comp == DailyExcessMinutesComposition(39, 28, 11)
        assert comp.work_excess_minutes + comp.early_return_minutes == 39

        # Early clamped to canonical_total_minutes when canonical < rounded early
        comp_clamped = split_excess_minutes(2400, 2400, canonical_total_minutes=20)
        assert comp_clamped == DailyExcessMinutesComposition(20, 0, 20)

        assert split_excess_minutes(2400, 600, canonical_total_minutes=0) == (
            DailyExcessMinutesComposition(0, 0, 0)
        )
        assert split_excess_minutes(2400, 600, canonical_total_minutes=-5) == (
            DailyExcessMinutesComposition(0, 0, 0)
        )


class TestSplitExcessDecimal:
    def test_repeating_decimal_precision_and_exact_sum(self):
        # 100s = 1.666667m, early=50s = 0.833333m -> work = 0.833334m
        comp = split_excess_decimal(100, 50)
        assert comp == DailyExcessDecimalComposition(
            excess_minutes=Decimal("1.666667"),
            work_excess_minutes=Decimal("0.833334"),
            early_return_minutes=Decimal("0.833333"),
        )
        assert comp.work_excess_minutes + comp.early_return_minutes == comp.excess_minutes

    def test_exact_values_have_six_decimal_places(self):
        comp = split_excess_decimal(2400, 600)
        assert comp.excess_minutes == Decimal("40.000000")
        assert comp.work_excess_minutes == Decimal("30.000000")
        assert comp.early_return_minutes == Decimal("10.000000")
        assert str(comp.excess_minutes) == "40.000000"

    def test_early_clamped_and_negatives(self):
        comp = split_excess_decimal(100, 500)
        assert comp == DailyExcessDecimalComposition(
            excess_minutes=Decimal("1.666667"),
            work_excess_minutes=Decimal("0.000000"),
            early_return_minutes=Decimal("1.666667"),
        )
        assert split_excess_decimal(-10, 5) == DailyExcessDecimalComposition(
            excess_minutes=Decimal("0.000000"),
            work_excess_minutes=Decimal("0.000000"),
            early_return_minutes=Decimal("0.000000"),
        )
        assert split_excess_decimal(60, -10) == DailyExcessDecimalComposition(
            excess_minutes=Decimal("1.000000"),
            work_excess_minutes=Decimal("1.000000"),
            early_return_minutes=Decimal("0.000000"),
        )


class TestReasonText:
    def test_build_reason_text_variants(self):
        assert (
            build_daily_excess_reason_text(30, 10)
            == "Excedente automático detectado: 30min de jornada excedente, 10min de almoço adiantado"
        )
        assert (
            build_daily_excess_reason_text(40, 0)
            == "Excedente automático detectado: 40min de jornada excedente"
        )
        assert (
            build_daily_excess_reason_text(0, 40)
            == "Excedente automático detectado: 40min de almoço adiantado"
        )
        assert build_daily_excess_reason_text(0, 0) == "Excedente automático detectado: "

    def test_parse_two_parts_valid(self):
        text = build_daily_excess_reason_text(30, 10)
        assert parse_daily_excess_reason_text(text, 40) == (30, 10)

    def test_parse_single_part_valid(self):
        assert (
            parse_daily_excess_reason_text(
                "Excedente automático detectado: 40min de jornada excedente",
                40,
            )
            == (40, 0)
        )
        assert (
            parse_daily_excess_reason_text(
                "Excedente automático detectado: 40min de almoço adiantado",
                40,
            )
            == (0, 40)
        )

    def test_parse_invalid_cases(self):
        assert parse_daily_excess_reason_text(None, 40) is None
        assert parse_daily_excess_reason_text("", 40) is None
        assert parse_daily_excess_reason_text("texto livre do gestor", 40) is None
        # Soma divergente
        assert (
            parse_daily_excess_reason_text(
                "Excedente automático detectado: 30min de jornada excedente, 5min de almoço adiantado",
                40,
            )
            is None
        )
        assert (
            parse_daily_excess_reason_text(
                "Excedente automático detectado: 30min de jornada excedente",
                40,
            )
            is None
        )
        assert (
            parse_daily_excess_reason_text(
                "Excedente automático detectado: 30min de almoço adiantado",
                40,
            )
            is None
        )

    def test_parse_ambiguous_duplicated_patterns(self):
        assert (
            parse_daily_excess_reason_text(
                "20min de jornada excedente e depois 20min de jornada excedente",
                40,
            )
            is None
        )
        assert (
            parse_daily_excess_reason_text(
                "10min de almoço adiantado e 30min de almoço adiantado",
                40,
            )
            is None
        )

    def test_parse_non_positive_expected_total(self):
        assert parse_daily_excess_reason_text(None, 0) == (0, 0)
        assert parse_daily_excess_reason_text("qualquer coisa", 0) == (0, 0)
        assert parse_daily_excess_reason_text(None, -1) is None


class TestStructuredValidators:
    def test_is_valid_structured_minutes(self):
        assert is_valid_structured_minutes(30, 10, 40) is True
        assert is_valid_structured_minutes(0, 0, 0) is True
        assert is_valid_structured_minutes(40, 0, 40) is True
        assert is_valid_structured_minutes(0, 40, 40) is True

        assert is_valid_structured_minutes(None, 10, 40) is False
        assert is_valid_structured_minutes(30, None, 40) is False
        assert is_valid_structured_minutes(-1, 41, 40) is False
        assert is_valid_structured_minutes(41, -1, 40) is False
        assert is_valid_structured_minutes(0, 0, 40) is False
        assert is_valid_structured_minutes(20, 10, 40) is False

    def test_is_valid_structured_decimal(self):
        assert is_valid_structured_decimal(Decimal(30), Decimal(10), Decimal(40)) is True
        assert is_valid_structured_decimal(Decimal(0), Decimal(0), Decimal(0)) is True
        assert is_valid_structured_decimal(30.0, 10.0, 40.0) is True
        assert (
            is_valid_structured_decimal(
                Decimal("0.833334"),
                Decimal("0.833333"),
                Decimal("1.666667"),
            )
            is True
        )
        # Dentro da tolerância de 0.00001
        assert (
            is_valid_structured_decimal(
                Decimal("29.999990"),
                Decimal("10.000000"),
                Decimal("40.000000"),
            )
            is True
        )
        # Fora da tolerância de 0.00001
        assert (
            is_valid_structured_decimal(
                Decimal("29.999989"),
                Decimal("10.000000"),
                Decimal("40.000000"),
            )
            is False
        )
        # 0+0 com total positivo deve ser rejeitado
        assert is_valid_structured_decimal(Decimal(0), Decimal(0), Decimal(40)) is False
        assert is_valid_structured_decimal(0.0, 0.0, 40.0) is False
        # Nulos e negativos
        assert is_valid_structured_decimal(None, Decimal(10), Decimal(10)) is False
        assert is_valid_structured_decimal(Decimal(10), None, Decimal(10)) is False
        assert is_valid_structured_decimal(Decimal(10), Decimal(0), None) is False
        assert is_valid_structured_decimal(Decimal(-1), Decimal(11), Decimal(10)) is False
        assert is_valid_structured_decimal(Decimal(11), Decimal(-1), Decimal(10)) is False
        assert is_valid_structured_decimal(Decimal(0), Decimal(0), Decimal(-5)) is False


class TestResolveDailyExcessComposition:
    def test_zero_and_negative_total_minutes(self):
        assert resolve_daily_excess_composition(total_minutes=0) == (0, 0)
        assert resolve_daily_excess_composition(total_minutes=-10) == (None, None)

    def test_primary_columns_win_over_diverging_reason_text(self):
        result = resolve_daily_excess_composition(
            total_minutes=40,
            primary_work_minutes=25,
            primary_early_minutes=15,
            reason_text=build_daily_excess_reason_text(30, 10),
        )
        assert result == (25, 15)

    def test_null_primary_falls_back_to_valid_summary(self):
        result = resolve_daily_excess_composition(
            total_minutes=40,
            primary_work_minutes=None,
            primary_early_minutes=None,
            summary_excess_minutes=Decimal("40.000000"),
            summary_work_minutes=Decimal("29.500000"),
            summary_early_minutes=Decimal("10.500000"),
            reason_text=build_daily_excess_reason_text(30, 10),
        )
        # Usa split_excess_minutes com canonical_total_minutes=40 -> (29, 11)
        assert result == (29, 11)

    def test_summary_zero_plus_zero_with_positive_total_is_ignored(self):
        result = resolve_daily_excess_composition(
            total_minutes=40,
            primary_work_minutes=None,
            primary_early_minutes=None,
            summary_excess_minutes=Decimal("40.000000"),
            summary_work_minutes=Decimal("0.000000"),
            summary_early_minutes=Decimal("0.000000"),
            reason_text=None,
        )
        assert result == (None, None)

        # Quando há texto válido, cai para o texto em vez de inventar 40+0
        result_with_text = resolve_daily_excess_composition(
            total_minutes=40,
            summary_excess_minutes=Decimal("40.000000"),
            summary_work_minutes=Decimal("0.000000"),
            summary_early_minutes=Decimal("0.000000"),
            reason_text=build_daily_excess_reason_text(10, 30),
        )
        assert result_with_text == (10, 30)

    def test_summary_with_diverging_total_is_ignored(self):
        result = resolve_daily_excess_composition(
            total_minutes=40,
            summary_excess_minutes=Decimal("35.000000"),
            summary_work_minutes=Decimal("20.000000"),
            summary_early_minutes=Decimal("15.000000"),
            reason_text=build_daily_excess_reason_text(30, 10),
        )
        assert result == (30, 10)

    def test_fallback_to_reason_text_single_and_two_parts(self):
        assert resolve_daily_excess_composition(
            total_minutes=40,
            reason_text="Excedente automático detectado: 40min de jornada excedente",
        ) == (40, 0)
        assert resolve_daily_excess_composition(
            total_minutes=40,
            reason_text="Excedente automático detectado: 40min de almoço adiantado",
        ) == (0, 40)
        assert resolve_daily_excess_composition(
            total_minutes=40,
            reason_text="Excedente automático detectado: 28min de jornada excedente, 12min de almoço adiantado",
        ) == (28, 12)

    def test_returns_none_tuple_when_all_missing_or_ambiguous(self):
        assert resolve_daily_excess_composition(total_minutes=40) == (None, None)
        assert (
            resolve_daily_excess_composition(
                total_minutes=40,
                reason_text="20min de jornada excedente e 20min de jornada excedente",
            )
            == (None, None)
        )

    def test_prefer_summary_true_vs_false(self):
        kwargs = {
            "total_minutes": 40,
            "primary_work_minutes": 30,
            "primary_early_minutes": 10,
            "summary_excess_minutes": Decimal("40.000000"),
            "summary_work_minutes": Decimal("18.000000"),
            "summary_early_minutes": Decimal("22.000000"),
            "reason_text": build_daily_excess_reason_text(35, 5),
        }
        assert resolve_daily_excess_composition(**kwargs, prefer_summary=False) == (30, 10)
        assert resolve_daily_excess_composition(**kwargs, prefer_summary=True) == (18, 22)

    def test_prefer_summary_falls_back_to_primary_when_summary_invalid(self):
        result = resolve_daily_excess_composition(
            total_minutes=40,
            primary_work_minutes=30,
            primary_early_minutes=10,
            summary_excess_minutes=Decimal("40.000000"),
            summary_work_minutes=Decimal("0.000000"),
            summary_early_minutes=Decimal("0.000000"),
            prefer_summary=True,
        )
        assert result == (30, 10)
