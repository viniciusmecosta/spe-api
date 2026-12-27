"""Composição e resolução pura de excedente diário (DAILY_EXCESS).

Sem dependências de banco de dados ou ORM; utiliza aritmética Decimal com
ROUND_HALF_UP consistente com `hours_to_minutes` e `docs/ajustes-minutos.md`.
"""

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

QUANT_6 = Decimal("0.000001")
_ONE = Decimal(1)
_ZERO = Decimal(0)
_SIXTY = Decimal(60)
_DECIMAL_TOLERANCE = Decimal("0.00001")

_WORK_REASON_RE = re.compile(r"(\d+)min de jornada excedente")
_EARLY_REASON_RE = re.compile(r"(\d+)min de almoço adiantado")


@dataclass(frozen=True)
class DailyExcessMinutesComposition:
    """Composição inteira em minutos com soma garantida igual a total_minutes."""

    total_minutes: int
    work_excess_minutes: int
    early_return_minutes: int


@dataclass(frozen=True)
class DailyExcessDecimalComposition:
    """Composição decimal em minutos (6 casas) com soma exata igual a excess_minutes."""

    excess_minutes: Decimal
    work_excess_minutes: Decimal
    early_return_minutes: Decimal


def seconds_to_minutes(seconds: float | Decimal) -> int:
    """Converte segundos para minutos inteiros usando ROUND_HALF_UP (clamped >= 0)."""
    sec = Decimal(str(seconds))
    if sec <= _ZERO:
        return 0
    return int((sec / _SIXTY).quantize(_ONE, rounding=ROUND_HALF_UP))


def format_minutes_hhmm(minutes: int) -> str:
    """Formata minutos inteiros como HH:MM sem sinal (negativos viram 00:00)."""
    safe = max(0, int(minutes))
    return f"{safe // 60:02d}:{safe % 60:02d}"


def split_excess_minutes(
    total_excess_seconds: float | Decimal,
    early_return_seconds: float | Decimal,
    *,
    canonical_total_minutes: int | None = None,
) -> DailyExcessMinutesComposition:
    """Divide o excedente em jornada excedente e almoço adiantado em minutos inteiros.

    Arredonda apenas o total (quando não fornecido) e o almoço adiantado, derivando
    a jornada por subtração para garantir `work + early == total`.
    """
    total_s = max(_ZERO, Decimal(str(total_excess_seconds)))
    early_s = min(total_s, max(_ZERO, Decimal(str(early_return_seconds))))
    total_min = (
        max(0, int(canonical_total_minutes))
        if canonical_total_minutes is not None
        else seconds_to_minutes(total_s)
    )
    if total_min == 0:
        return DailyExcessMinutesComposition(0, 0, 0)

    early_min = min(total_min, max(0, seconds_to_minutes(early_s)))
    work_min = total_min - early_min
    return DailyExcessMinutesComposition(
        total_minutes=total_min,
        work_excess_minutes=work_min,
        early_return_minutes=early_min,
    )


def split_excess_decimal(
    total_excess_seconds: float | Decimal,
    early_return_seconds: float | Decimal,
) -> DailyExcessDecimalComposition:
    """Divide o excedente em minutos decimais com 6 casas e soma exata."""
    total_s = max(_ZERO, Decimal(str(total_excess_seconds)))
    early_s = min(total_s, max(_ZERO, Decimal(str(early_return_seconds))))
    excess_min = (total_s / _SIXTY).quantize(QUANT_6, rounding=ROUND_HALF_UP)
    early_min = min(excess_min, (early_s / _SIXTY).quantize(QUANT_6, rounding=ROUND_HALF_UP))
    work_min = excess_min - early_min
    return DailyExcessDecimalComposition(
        excess_minutes=excess_min,
        work_excess_minutes=work_min,
        early_return_minutes=early_min,
    )


def build_daily_excess_reason_text(
    work_excess_minutes: int,
    early_return_minutes: int,
) -> str:
    """Monta a descrição automática padrão de DAILY_EXCESS."""
    parts: list[str] = []
    if work_excess_minutes > 0:
        parts.append(f"{work_excess_minutes}min de jornada excedente")
    if early_return_minutes > 0:
        parts.append(f"{early_return_minutes}min de almoço adiantado")
    return "Excedente automático detectado: " + ", ".join(parts)


def parse_daily_excess_reason_text(
    reason_text: str | None,
    expected_total_minutes: int,
) -> tuple[int, int] | None:
    """Extrai (jornada_min, almoco_min) do texto automático quando não ambíguo e consistente."""
    if expected_total_minutes <= 0:
        return (0, 0) if expected_total_minutes == 0 else None
    if not reason_text:
        return None

    work_matches = _WORK_REASON_RE.findall(reason_text)
    early_matches = _EARLY_REASON_RE.findall(reason_text)
    if len(work_matches) > 1 or len(early_matches) > 1:
        return None

    if work_matches and early_matches:
        work = int(work_matches[0])
        early = int(early_matches[0])
        return (work, early) if work + early == expected_total_minutes else None
    if work_matches:
        work = int(work_matches[0])
        return (work, 0) if work == expected_total_minutes else None
    if early_matches:
        early = int(early_matches[0])
        return (0, early) if early == expected_total_minutes else None
    return None


def is_valid_structured_minutes(
    work_minutes: int | None,
    early_minutes: int | None,
    total_minutes: int,
) -> bool:
    """Valida se as colunas inteiras de composição são não-negativas e somam total_minutes."""
    return (
        work_minutes is not None
        and early_minutes is not None
        and work_minutes >= 0
        and early_minutes >= 0
        and (work_minutes + early_minutes == total_minutes)
    )


def is_valid_structured_decimal(
    work_minutes: Decimal | float | None,
    early_minutes: Decimal | float | None,
    excess_minutes: Decimal | float | None,
) -> bool:
    """Valida composição decimal do resumo, rejeitando 0+0 para excesso positivo."""
    if work_minutes is None or early_minutes is None or excess_minutes is None:
        return False

    work = Decimal(str(work_minutes))
    early = Decimal(str(early_minutes))
    excess = Decimal(str(excess_minutes))
    if work < _ZERO or early < _ZERO or excess < _ZERO:
        return False
    if excess == _ZERO:
        return work == _ZERO and early == _ZERO
    if work == _ZERO and early == _ZERO:
        return False
    return abs((work + early) - excess) <= _DECIMAL_TOLERANCE


def _resolve_from_summary(
    total_minutes: int,
    summary_excess_minutes: Decimal | float | None,
    summary_work_minutes: Decimal | float | None,
    summary_early_minutes: Decimal | float | None,
) -> tuple[int, int] | None:
    if not is_valid_structured_decimal(
        summary_work_minutes,
        summary_early_minutes,
        summary_excess_minutes,
    ):
        return None

    excess_dec = Decimal(str(summary_excess_minutes))
    early_dec = Decimal(str(summary_early_minutes))
    if int(excess_dec.quantize(_ONE, rounding=ROUND_HALF_UP)) != total_minutes:
        return None

    comp = split_excess_minutes(
        excess_dec * _SIXTY,
        early_dec * _SIXTY,
        canonical_total_minutes=total_minutes,
    )
    return (comp.work_excess_minutes, comp.early_return_minutes)


def resolve_daily_excess_composition(
    *,
    total_minutes: int,
    primary_work_minutes: int | None = None,
    primary_early_minutes: int | None = None,
    summary_excess_minutes: Decimal | float | None = None,
    summary_work_minutes: Decimal | float | None = None,
    summary_early_minutes: Decimal | float | None = None,
    reason_text: str | None = None,
    prefer_summary: bool = False,
) -> tuple[int | None, int | None]:
    """Resolve (jornada_min, almoco_min) seguindo a prioridade definida por contexto."""
    if total_minutes <= 0:
        return (0, 0) if total_minutes == 0 else (None, None)

    primary = (
        (primary_work_minutes, primary_early_minutes)
        if is_valid_structured_minutes(primary_work_minutes, primary_early_minutes, total_minutes)
        else None
    )
    summary = _resolve_from_summary(
        total_minutes,
        summary_excess_minutes,
        summary_work_minutes,
        summary_early_minutes,
    )

    ordered = (summary, primary) if prefer_summary else (primary, summary)
    for candidate in ordered:
        if candidate is not None:
            return candidate

    parsed = parse_daily_excess_reason_text(reason_text, total_minutes)
    if parsed is not None:
        return parsed

    return (None, None)
