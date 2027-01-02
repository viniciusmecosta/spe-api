from datetime import date, datetime, time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    SmallInteger,
    String,
    Time,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import settings
from app.database.base import Base
from app.shared.enums import UserRole

if TYPE_CHECKING:
    from app.features.devices.device_models import UserBiometric
    from app.features.time_records.time_record_models import TimeRecord


def get_local_time():
    return datetime.now(ZoneInfo(settings.TIMEZONE))


class UserWorkScheduleConfig(Base):
    __tablename__ = "user_work_schedule_configs"
    __table_args__ = (CheckConstraint("day_of_week BETWEEN 0 AND 6", name="user_work_schedule_configs_day_of_week_check"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    day_of_week: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    daily_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    entry_1: Mapped[time | None] = mapped_column(Time, nullable=True)
    exit_1: Mapped[time | None] = mapped_column(Time, nullable=True)
    entry_2: Mapped[time | None] = mapped_column(Time, nullable=True)
    exit_2: Mapped[time | None] = mapped_column(Time, nullable=True)
    valid_from: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_daily_excess_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=True)

    user: Mapped["User"] = relationship("User", back_populates="historical_schedules")


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('EMPLOYEE', 'SUPERVISOR', 'MANAGER', 'MAINTAINER')", name="users_role_check"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    username: Mapped[str] = mapped_column(String, unique=True, index=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String, unique=True, index=True, nullable=True)
    cpf: Mapped[str | None] = mapped_column(String, unique=True, index=True, nullable=True)
    pis: Mapped[str | None] = mapped_column(String, nullable=True)
    endereco: Mapped[str | None] = mapped_column(String, nullable=True)
    data_nascimento: Mapped[date | None] = mapped_column(Date, nullable=True)
    password_hash: Mapped[str | None] = mapped_column(String)
    password_change_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    auth_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    role: Mapped[UserRole] = mapped_column(Enum(UserRole, native_enum=False, length=50), default=UserRole.EMPLOYEE, nullable=False)
    can_manual_punch_desktop: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    can_manual_punch_mobile: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    can_export_report: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_exempt_from_rules: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_tolerance_exempt: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    auto_print_receipt: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=get_local_time, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=get_local_time, onupdate=get_local_time, nullable=False)

    historical_schedules: Mapped[list["UserWorkScheduleConfig"]] = relationship("UserWorkScheduleConfig", back_populates="user", cascade="all, delete-orphan")
    time_records: Mapped[list["TimeRecord"]] = relationship("TimeRecord", back_populates="user", foreign_keys="TimeRecord.user_id")
    biometrics: Mapped[list["UserBiometric"]] = relationship("UserBiometric", back_populates="user", cascade="all, delete-orphan")

    current_schedules_rel: Mapped[list["UserWorkScheduleConfig"]] = relationship(
        "UserWorkScheduleConfig",
        primaryjoin="and_(User.id == UserWorkScheduleConfig.user_id, "
                    "UserWorkScheduleConfig.valid_from <= func.current_date(), "
                    "or_(UserWorkScheduleConfig.valid_until.is_(None), UserWorkScheduleConfig.valid_until >= func.current_date()))",
        viewonly=True,
    )

    @property
    def current_schedules(self):
        return self.current_schedules_rel
