import datetime as dt
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Time,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.database.base import Base
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType

if TYPE_CHECKING:
    from app.features.time_records.time_record_models import TimeRecord
    from app.features.users.user_models import User


def get_local_time():
    return datetime.now(ZoneInfo(settings.TIMEZONE))


def hours_to_minutes(value):
    return int((Decimal(str(value)) * 60).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if value is not None else None


class AdjustmentRequest(Base):
    __tablename__ = "adjustment_requests"
    __table_args__ = (
        Index('idx_adj_user_date', 'user_id', 'target_date'),
        Index('idx_adj_status', 'status'),
    )

    USERS_ID = "users.id"
    SET_NULL_ACTION = "SET NULL"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey(USERS_ID, ondelete="CASCADE"), nullable=False)
    adjustment_type: Mapped[AdjustmentType] = mapped_column(Enum(AdjustmentType), nullable=False)
    record_type: Mapped[RecordType | None] = mapped_column(Enum(RecordType), nullable=True)
    target_date: Mapped[date] = mapped_column(Date, nullable=False)
    time: Mapped[dt.time | None] = mapped_column(Time, nullable=True)
    amount_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reason_text: Mapped[str | None] = mapped_column(String, nullable=True)

    status: Mapped[AdjustmentStatus] = mapped_column(Enum(AdjustmentStatus), default=AdjustmentStatus.PENDING, nullable=False)
    manager_id: Mapped[int | None] = mapped_column(Integer, ForeignKey(USERS_ID, ondelete=SET_NULL_ACTION), nullable=True)
    manager_comment: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=get_local_time, nullable=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[int | None] = mapped_column(Integer, ForeignKey(USERS_ID, ondelete=SET_NULL_ACTION), nullable=True)
    approved_amount_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    work_excess_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    early_return_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    applied_time_record_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("time_records.id", name="fk_adjustment_applied_record",
                                                       ondelete=SET_NULL_ACTION, use_alter=True), nullable=True)

    user: Mapped["User"] = relationship("User", foreign_keys=[user_id], backref="adjustment_requests")
    manager: Mapped["User | None"] = relationship("User", foreign_keys=[manager_id], backref="reviewed_adjustments")
    attachments: Mapped[list["AdjustmentAttachment"]] = relationship("AdjustmentAttachment", back_populates="request")

    if TYPE_CHECKING:
        time_records: list["TimeRecord"]

    @property
    def amount_hours(self):
        return self.amount_minutes / 60 if self.amount_minutes is not None else None

    @amount_hours.setter
    def amount_hours(self, value):
        self.amount_minutes = hours_to_minutes(value)

    @property
    def approved_amount_hours(self):
        return self.approved_amount_minutes / 60 if self.approved_amount_minutes is not None else None

    @approved_amount_hours.setter
    def approved_amount_hours(self, value):
        self.approved_amount_minutes = hours_to_minutes(value)

    @property
    def user_name(self):
        return self.user.name if self.user and self.user.name else "Desconhecido"

    @property
    def manager_name(self) -> str | None:
        return self.manager.name if self.manager else None


class AdjustmentAttachment(Base):
    __tablename__ = "adjustment_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    adjustment_request_id: Mapped[int] = mapped_column(Integer, ForeignKey("adjustment_requests.id", ondelete="CASCADE"), nullable=False)
    file_path: Mapped[str] = mapped_column(String, nullable=False)
    file_type: Mapped[str] = mapped_column(String, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=get_local_time, nullable=False)

    request: Mapped["AdjustmentRequest"] = relationship("AdjustmentRequest", back_populates="attachments")
