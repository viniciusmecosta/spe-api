from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class DailySummary(Base):
    __tablename__ = "daily_summaries"
    __table_args__ = (
        UniqueConstraint("user_id", "apuration_date", name="uq_daily_summaries_user_date"),
        CheckConstraint(
            "worked_minutes >= 0 AND accounted_minutes >= 0 AND expected_minutes >= 0 "
            "AND excess_minutes >= 0 AND authorized_excess_minutes >= 0 "
            "AND missing_minutes >= 0 AND waiver_minutes >= 0",
            name="ck_daily_summaries_nonnegative",
        ),
        CheckConstraint(
            "authorized_excess_minutes <= excess_minutes",
            name="ck_daily_summaries_authorized",
        ),
        CheckConstraint(
            "accounted_minutes <= worked_minutes", name="ck_daily_summaries_accounted"
        ),
        CheckConstraint(
            "work_excess_minutes >= 0 AND early_return_minutes >= 0",
            name="ck_daily_summaries_excess_components_nonnegative",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    apuration_date: Mapped[date] = mapped_column(Date, nullable=False)
    worked_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    accounted_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    expected_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    excess_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    work_excess_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    early_return_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    authorized_excess_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    missing_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    waiver_minutes: Mapped[Decimal] = mapped_column(Numeric(14, 6), nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))
