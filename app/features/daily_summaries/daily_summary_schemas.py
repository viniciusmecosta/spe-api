from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class DaySummaryValues:
    worked_minutes: float
    accounted_minutes: float
    expected_minutes: float
    excess_minutes: float | Decimal
    authorized_excess_minutes: float | Decimal
    missing_minutes: float
    waiver_minutes: float
    work_excess_minutes: float | Decimal = Decimal(0)
    early_return_minutes: float | Decimal = Decimal(0)
