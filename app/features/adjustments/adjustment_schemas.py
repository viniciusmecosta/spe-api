from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    computed_field,
    model_validator,
)

from app.features.adjustments.adjustment_models import hours_to_minutes
from app.features.time_records.time_record_schemas import TimeRecordSimple
from app.shared.daily_excess_composition import resolve_daily_excess_composition
from app.shared.enums import AdjustmentStatus, AdjustmentType, RecordType
from app.shared.timezone import to_app_timezone
from app.shared.validation import BusinessDate


class MinuteInput(BaseModel):
    @model_validator(mode='before')
    @classmethod
    def parse_minutes(cls, value):
        if not isinstance(value, dict):
            return value
        value = dict(value)
        for minutes, hours in (('amount_minutes', 'amount_hours'), ('approved_amount_minutes', 'approved_amount_hours')):
            if minutes in value:
                amount = value.pop(minutes)
                if hours in value:
                    raise ValueError('Informe apenas uma unidade para a duração.')
                if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int)):
                    raise ValueError('A duração deve ser informada em minutos inteiros.')
                value[hours] = amount / 60 if amount is not None else None
        return value


class AdjustmentRequestBase(MinuteInput):
    adjustment_type: AdjustmentType
    target_date: date
    record_type: RecordType | None = None
    time: dt_time | None = None
    amount_hours: float | None = None
    reason_text: str | None = None


class AdjustmentRequestCreate(AdjustmentRequestBase):
    target_date: BusinessDate
    amount_hours: float | None = Field(default=None, gt=0, allow_inf_nan=False)

    @model_validator(mode='after')
    def validate_rules(self) -> 'AdjustmentRequestCreate':
        if self.adjustment_type == AdjustmentType.WAIVER:
            if not self.amount_hours or not self.reason_text:
                raise ValueError("Abono requer quantidade de horas e observação.")
        else:
            if not self.record_type or self.time is None:
                raise ValueError("Ajuste de ponto requer tipo (Entrada/Saída) e horário.")
            if self.adjustment_type in [AdjustmentType.OTHER, AdjustmentType.DELETE_PUNCH] and not self.reason_text:
                raise ValueError("Este tipo de ajuste requer observação obrigatória.")
        return self


class AdjustmentWaiverCreate(MinuteInput):
    user_id: int
    target_date: BusinessDate
    amount_hours: float = Field(gt=0, le=10, allow_inf_nan=False)
    reason_text: str


class AdjustmentApproveRequest(MinuteInput):
    comment: str | None = None
    approved_amount_hours: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class AdjustmentReviewRequest(MinuteInput):
    status: Literal[AdjustmentStatus.APPROVED, AdjustmentStatus.REJECTED]
    comment: str | None = None
    approved_amount_hours: float | None = Field(default=None, ge=0, allow_inf_nan=False)

    @model_validator(mode='after')
    def validate_review(self) -> 'AdjustmentReviewRequest':
        if self.status == AdjustmentStatus.REJECTED:
            if not self.comment or not self.comment.strip():
                raise ValueError("A rejeição requer uma justificativa.")
            if self.approved_amount_hours is not None:
                raise ValueError("Uma rejeição não pode conter horas aprovadas.")
        return self

    model_config = ConfigDict(extra='forbid')


class AdjustmentAttachmentResponse(BaseModel):
    id: int
    adjustment_request_id: int = Field(exclude=True)
    file_path: str
    file_type: str
    uploaded_at: datetime

    @computed_field
    def url(self) -> str:
        return f"/api/v1/adjustments/{self.adjustment_request_id}/download"

    model_config = ConfigDict(from_attributes=True)


class AdjustmentExpectedSchedule(BaseModel):
    entry_1: str | None = None
    exit_1: str | None = None
    entry_2: str | None = None
    exit_2: str | None = None
    daily_minutes: int

    model_config = ConfigDict(from_attributes=True)


class AdjustmentRequestResponse(AdjustmentRequestBase):
    id: int
    user_id: int
    user_name: str
    status: AdjustmentStatus
    manager_id: int | None = None
    manager_name: str | None = None
    manager_comment: str | None = None
    approved_amount_hours: float | None = None
    created_at: datetime
    reviewed_at: datetime | None = None
    attachments: list[AdjustmentAttachmentResponse] = []
    time_records: list[TimeRecordSimple] = []
    expected_schedule: AdjustmentExpectedSchedule | None = None

    _work_excess_minutes: int | None = PrivateAttr(default=None)
    _early_return_minutes: int | None = PrivateAttr(default=None)
    _daily_excess_context: dict[str, Any] | None = PrivateAttr(default=None)

    @model_validator(mode="wrap")
    @classmethod
    def _capture_daily_excess_context(
        cls, value: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        instance = handler(value)
        if isinstance(value, cls):
            instance._work_excess_minutes = value._work_excess_minutes
            instance._early_return_minutes = value._early_return_minutes
            instance._daily_excess_context = (
                dict(value._daily_excess_context)
                if value._daily_excess_context is not None
                else None
            )
            return instance

        if isinstance(value, dict):
            work_excess = value.get("work_excess_minutes")
            early_return = value.get("early_return_minutes")
            context = value.get("_daily_excess_context")
        else:
            work_excess = getattr(value, "work_excess_minutes", None)
            early_return = getattr(value, "early_return_minutes", None)
            context = getattr(value, "_daily_excess_context", None)

        instance._work_excess_minutes = work_excess
        instance._early_return_minutes = early_return
        instance._daily_excess_context = dict(context) if isinstance(context, dict) else None
        return instance

    @computed_field  # type: ignore[prop-decorator]
    @property
    def amount_minutes(self) -> int | None:
        return hours_to_minutes(self.amount_hours)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def approved_amount_minutes(self) -> int | None:
        return hours_to_minutes(self.approved_amount_hours)

    def _build_extra_time_info(self) -> dict:
        extra_mins = self.amount_minutes if self.amount_minutes else 0
        actual_time = self.time.strftime("%H:%M") if self.time else "--:--"
        expected = "--:--"
        if self.time and self.amount_hours:
            dummy = datetime.combine(self.target_date, self.time)
            expected_dt = dummy + timedelta(minutes=extra_mins + 5)
            expected = expected_dt.strftime("%H:%M")
        return {
            "tempo_extra_minutos": extra_mins,
            "horario_batido": actual_time,
            "horario_esperado": expected
        }

    def _build_daily_excess_info(self) -> dict:
        total_mins = self.amount_minutes
        extra_mins = total_mins if total_mins is not None else 0
        approved_mins = self.approved_amount_minutes
        ctx = self._daily_excess_context or {}

        if total_mins is None:
            work_mins: int | None = None
            early_mins: int | None = None
        else:
            work_mins, early_mins = resolve_daily_excess_composition(
                total_minutes=total_mins,
                primary_work_minutes=self._work_excess_minutes,
                primary_early_minutes=self._early_return_minutes,
                summary_excess_minutes=ctx.get("summary_excess_minutes"),
                summary_work_minutes=ctx.get("summary_work_minutes"),
                summary_early_minutes=ctx.get("summary_early_minutes"),
                reason_text=self.reason_text,
                prefer_summary=False,
            )

        return {
            "tempo_excedente_minutos": extra_mins,
            "tempo_aprovado_minutos": approved_mins,
            "motivo": self.reason_text,
            "jornada_excedente_minutos": work_mins,
            "almoco_adiantado_minutos": early_mins,
            "trabalhado_minutos": ctx.get("worked_minutes"),
            "expediente_previsto_minutos": ctx.get("expected_minutes"),
            "periodo_fechado": bool(ctx.get("period_closed", False)),
        }

    def _build_punch_info(self) -> dict:
        req_time = self.time.strftime("%H:%M") if self.time else "--:--"
        return {
            "horario_solicitado": req_time,
            "tipo_batida": self.record_type.value if self.record_type else None,
            "batidas_do_dia": [
                to_app_timezone(record.record_datetime).strftime("%H:%M")
                for record in self.time_records
            ]
        }

    @computed_field
    def metadata_info(self) -> dict:
        if self.adjustment_type == AdjustmentType.EXTRA_TIME:
            return self._build_extra_time_info()
        if self.adjustment_type == AdjustmentType.DAILY_EXCESS:
            return self._build_daily_excess_info()
        if self.adjustment_type in [AdjustmentType.FORGOT_PUNCH, AdjustmentType.PUNCH_NOT_COUNTED, AdjustmentType.DELETE_PUNCH]:
            return self._build_punch_info()
        if self.adjustment_type == AdjustmentType.WAIVER:
            return {"horas_abonadas": self.amount_hours}
        return {}

    model_config = ConfigDict(from_attributes=True)


class UserAdjustmentSummaryItem(BaseModel):
    user_id: int
    user_name: str
    pending_count: int
    history_count: int
    oldest_pending_date: date | None = None


class TeamAdjustmentSummaryResponse(BaseModel):
    total_pending: int
    total_history: int
    employees: list[UserAdjustmentSummaryItem]
