from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import Depends, HTTPException, UploadFile, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DomainException
from app.database.unit_of_work import transactional, unit_of_work
from app.features.adjustments.adjustment_actions import adjustment_action
from app.features.adjustments.adjustment_exceptions import (
    AdjustmentAttachmentNotFoundError,
    AdjustmentNotFoundError,
    AdjustmentPermissionError,
    AttachmentFileNotFoundError,
    CorruptedAttachmentError,
    ExcessApprovalLimitError,
    InvalidAdjustmentFilenameError,
    InvalidAdjustmentTypeError,
    InvalidAttachmentFormatError,
    WaiverAttachmentRequiredError,
    WaiverLimitExceededError,
)
from app.features.adjustments.adjustment_models import (
    AdjustmentRequest,
    hours_to_minutes,
)
from app.features.adjustments.adjustment_repository import (
    AsyncAdjustmentRepository,
    async_adjustment_repository,
)
from app.features.adjustments.adjustment_schemas import (
    AdjustmentExpectedSchedule,
    AdjustmentRequestCreate,
    AdjustmentRequestResponse,
    AdjustmentReviewRequest,
    AdjustmentWaiverCreate,
    TeamAdjustmentSummaryResponse,
    UserAdjustmentSummaryItem,
)
from app.features.daily_summaries.daily_summary_service import daily_summary_service
from app.features.payroll.payroll_repository import async_payroll_repository
from app.features.payroll.payroll_service import payroll_service
from app.features.system.audit_service import audit_service, serialize_model
from app.features.time_records.time_record_models import TimeRecord
from app.features.users.user_exceptions import UserNotFoundError
from app.features.users.user_models import User, UserWorkScheduleConfig
from app.features.users.user_repository import async_user_repository
from app.shared import deps
from app.shared.enums import (
    SUPERVISION_ROLES,
    AdjustmentStatus,
    AdjustmentType,
    UserRole,
)
from app.shared.storage import resolve_stored_file
from app.shared.timezone import local_day_bounds, to_app_timezone
from app.shared.upload_storage import UploadCategory, upload_storage
from app.shared.work_schedule_time import schedule_expected_seconds

NOT_FOUND_MSG = "Solicitação não encontrada."


class AdjustmentService:
    def __init__(
        self,
            db: Annotated[AsyncSession, Depends(deps.get_async_db)] = None,
            repo: Annotated[AsyncAdjustmentRepository, Depends()] = None,
    ):
        self.db = db
        self._repo = repo

    @property
    def repo(self) -> AsyncAdjustmentRepository:
        return self._repo if self._repo is not None else async_adjustment_repository

    @repo.setter
    def repo(self, value: AsyncAdjustmentRepository) -> None:
        self._repo = value

    async def _enrich_adjustments_with_records(
        self, db: AsyncSession, adjustments: list[AdjustmentRequest]
    ) -> list[AdjustmentRequest]:
        if not adjustments:
            return []

        dates_by_user: dict[int, set[date]] = {}
        for adj in adjustments:
            dates_by_user.setdefault(adj.user_id, set()).add(adj.target_date)

        user_conditions = []
        for uid, dates in sorted(dates_by_user.items()):
            bounds = [local_day_bounds(d) for d in sorted(dates)]
            if len(bounds) == 1:
                start_dt, end_dt = bounds[0]
                date_condition = and_(
                    TimeRecord.record_datetime >= start_dt,
                    TimeRecord.record_datetime < end_dt,
                )
            else:
                date_condition = or_(
                    *(
                        and_(
                            TimeRecord.record_datetime >= start_dt,
                            TimeRecord.record_datetime < end_dt,
                        )
                        for start_dt, end_dt in bounds
                    )
                )
            user_conditions.append(and_(TimeRecord.user_id == uid, date_condition))

        records_filter = user_conditions[0] if len(user_conditions) == 1 else or_(*user_conditions)

        stmt = (
            select(TimeRecord)
            .where(
                records_filter,
                TimeRecord.is_ignored.is_(False),
                TimeRecord.deleted_at.is_(None),
            )
            .order_by(TimeRecord.record_datetime.asc())
        )
        result = await db.scalars(stmt)
        records = result.all()

        records_by_pair: dict[tuple[int, date], list[TimeRecord]] = {}
        for record in records:
            key = (record.user_id, to_app_timezone(record.record_datetime).date())
            records_by_pair.setdefault(key, []).append(record)

        for adj in adjustments:
            adj.time_records = list(records_by_pair.get((adj.user_id, adj.target_date), ()))

        schedule_conditions = [
            and_(
                UserWorkScheduleConfig.user_id == uid,
                UserWorkScheduleConfig.day_of_week.in_(sorted({d.weekday() for d in dates})),
                UserWorkScheduleConfig.valid_from <= max(dates),
                or_(
                    UserWorkScheduleConfig.valid_until.is_(None),
                    UserWorkScheduleConfig.valid_until >= min(dates),
                ),
            )
            for uid, dates in sorted(dates_by_user.items())
        ]
        schedules_filter = (
            schedule_conditions[0]
            if len(schedule_conditions) == 1
            else or_(*schedule_conditions)
        )
        schedules_stmt = (
            select(UserWorkScheduleConfig)
            .where(schedules_filter)
            .order_by(
                UserWorkScheduleConfig.valid_from.desc(),
                UserWorkScheduleConfig.id.desc(),
            )
        )
        schedule_rows = (await db.scalars(schedules_stmt)).all()
        schedules_by_user_weekday: dict[tuple[int, int], list[UserWorkScheduleConfig]] = {}
        for sched in schedule_rows:
            schedules_by_user_weekday.setdefault(
                (sched.user_id, sched.day_of_week), []
            ).append(sched)

        for adj in adjustments:
            candidates = schedules_by_user_weekday.get(
                (adj.user_id, adj.target_date.weekday()), ()
            )
            matched_sched = next(
                (
                    sched
                    for sched in candidates
                    if sched.valid_from <= adj.target_date
                    and (sched.valid_until is None or sched.valid_until >= adj.target_date)
                ),
                None,
            )
            if matched_sched is not None:
                expected_minutes = int(
                    (
                        Decimal(str(schedule_expected_seconds(matched_sched))) / Decimal(60)
                    ).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                )
                adj.expected_schedule = AdjustmentExpectedSchedule(  # type: ignore[attr-defined]
                    entry_1=matched_sched.entry_1.strftime("%H:%M") if matched_sched.entry_1 else None,
                    exit_1=matched_sched.exit_1.strftime("%H:%M") if matched_sched.exit_1 else None,
                    entry_2=matched_sched.entry_2.strftime("%H:%M") if matched_sched.entry_2 else None,
                    exit_2=matched_sched.exit_2.strftime("%H:%M") if matched_sched.exit_2 else None,
                    daily_minutes=expected_minutes,
                )
            else:
                adj.expected_schedule = None  # type: ignore[attr-defined]

        excess_adjustments = [
            a for a in adjustments if a.adjustment_type == AdjustmentType.DAILY_EXCESS
        ]
        if excess_adjustments:
            excess_pairs = sorted({(a.user_id, a.target_date) for a in excess_adjustments})
            summaries_by_pair = await daily_summary_service.load_rows_by_user_dates(
                db, excess_pairs
            )
            periods = sorted(
                {(a.target_date.year, a.target_date.month) for a in excess_adjustments}
            )
            closed_periods = await async_payroll_repository.get_closed_periods(db, periods)

            for adj in excess_adjustments:
                summary = summaries_by_pair.get((adj.user_id, adj.target_date))
                if summary is not None:
                    worked_min: int | None = int(
                        Decimal(str(summary.worked_minutes)).quantize(
                            Decimal(1), rounding=ROUND_HALF_UP
                        )
                    )
                    expected_min: int | None = int(
                        Decimal(str(summary.expected_minutes)).quantize(
                            Decimal(1), rounding=ROUND_HALF_UP
                        )
                    )
                else:
                    worked_min = None
                    expected_min = None

                adj._daily_excess_context = {  # type: ignore[attr-defined]
                    "worked_minutes": worked_min,
                    "expected_minutes": expected_min,
                    "period_closed": (adj.target_date.year, adj.target_date.month) in closed_periods,
                    "summary_excess_minutes": summary.excess_minutes if summary is not None else None,
                    "summary_work_minutes": summary.work_excess_minutes if summary is not None else None,
                    "summary_early_minutes": summary.early_return_minutes if summary is not None else None,
                }

        return adjustments

    async def _validate_waiver_limit(self, db: AsyncSession, user_id: int, target_date: date,
                                     amount_hours: float | None):
        import math
        if amount_hours is None or not math.isfinite(amount_hours) or amount_hours <= 0 or not hours_to_minutes(amount_hours):
            raise WaiverLimitExceededError("O abono deve informar uma quantidade positiva e finita de horas.")
        await self.repo.lock_waivers(db, user_id, target_date)

        existing_waivers = await self.repo.get_waivers_by_user_and_date(db, user_id, target_date)
        existing_hours = sum(w.amount_hours for w in existing_waivers if w.amount_hours)

        if existing_hours + amount_hours > 10.0:
            remaining = max(0.0, 10.0 - existing_hours)
            raise WaiverLimitExceededError(
                f"Limite máximo de 10 horas de abono por dia excedido. Horas disponíveis para esta data: {remaining}h."
            )

    async def _validate_waiver_reactivation(self, db: AsyncSession, request: AdjustmentRequest) -> None:
        # Abonos rejeitados saem da soma do dia; ao voltar, precisam caber no limite de novo.
        if (request.adjustment_type == AdjustmentType.WAIVER and request.status == AdjustmentStatus.REJECTED
                and request.amount_hours):
            await self._validate_waiver_limit(db, request.user_id, request.target_date, request.amount_hours)

    async def _build_response(self, session: AsyncSession, adjustment: AdjustmentRequest) -> AdjustmentRequestResponse:
        enriched = await self._enrich_adjustments_with_records(session, [adjustment])
        response = AdjustmentRequestResponse.model_validate(enriched[0])
        response.model_dump(mode="json")
        return response

    async def _validate_period_open(self, session: AsyncSession, target_date: date) -> None:
        await payroll_service.async_validate_period_open(session, target_date)

    async def get_summary_by_user(
            self,
            db: AsyncSession | None = None,
            *,
            adjustment_type: AdjustmentType | None = None,
            include_inactive: bool = False,
    ) -> TeamAdjustmentSummaryResponse:
        session = db if db is not None else self.db
        assert session is not None
        rows = await self.repo.get_summary_by_user(
            session,
            adjustment_type=adjustment_type,
            include_inactive=include_inactive,
        )
        employees = [UserAdjustmentSummaryItem.model_validate(row) for row in rows]
        return TeamAdjustmentSummaryResponse(
            total_pending=sum(item.pending_count for item in employees),
            total_history=sum(item.history_count for item in employees),
            employees=employees,
        )

    async def list_adjustments(
            self, current_user: User, scope: Literal["mine", "team"] = "mine",
            skip: int = 0, limit: int = 100, month: int | None = None,
            year: int | None = None, status: str | None = None,
            order_by: str = "created_at", order_direction: str = "desc",
            user_id: int | None = None, adjustment_type: AdjustmentType | None = None,
    ) -> list[AdjustmentRequest]:
        filters: dict[str, Any] = {
            "skip": skip,
            "limit": limit,
            "month": month,
            "year": year,
            "status": status,
            "order_by": order_by,
            "order_direction": order_direction,
            "adjustment_type": adjustment_type,
        }
        if scope == "mine":
            return await self.get_my_enriched(user_id=current_user.id, **filters)
        if scope != "team":
            raise DomainException(status_code=422, detail="Escopo de ajustes inválido.")
        if current_user.role not in SUPERVISION_ROLES:
            raise AdjustmentPermissionError("Acesso negado aos ajustes da equipe.")
        return await self.get_all_enriched(user_id=user_id, **filters)

    async def get_all_enriched(
            self, db: AsyncSession | None = None, skip: int = 0, limit: int = 100,
            month: int | None = None, year: int | None = None,
            status: str | None = None,
            order_by: str = "created_at", order_direction: str = "desc",
            user_id: int | None = None, adjustment_type: AdjustmentType | None = None,
    ) -> list[AdjustmentRequest]:
        session = db if db is not None else self.db
        assert session is not None
        adjustments = await self.repo.get_all(
            session, skip, limit, month, year, status, order_by, order_direction,
            target_user_id=user_id, adjustment_type=adjustment_type,
        )
        return await self._enrich_adjustments_with_records(session, adjustments)

    async def get_my_enriched(
            self, db: AsyncSession | None = None, user_id: int = 0, skip: int = 0, limit: int = 100,
            month: int | None = None, year: int | None = None,
            status: str | None = None,
            order_by: str = "created_at", order_direction: str = "desc",
            adjustment_type: AdjustmentType | None = None,
    ) -> list[AdjustmentRequest]:
        session = db if db is not None else self.db
        assert session is not None
        adjustments = await self.repo.get_all_by_user(
            session, user_id, skip, limit, month, year, status, order_by, order_direction,
            adjustment_type=adjustment_type,
        )
        return await self._enrich_adjustments_with_records(session, adjustments)

    @transactional
    async def create_adjustment_request(self, db: AsyncSession | None = None, user_id: int = 0,
                                  obj_in: AdjustmentRequestCreate | None = None) -> AdjustmentRequestResponse:
        session = db if db is not None else self.db
        assert session is not None
        assert obj_in is not None
        await self._validate_period_open(session, obj_in.target_date)

        if obj_in.adjustment_type == AdjustmentType.EXTRA_TIME:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Hora extra manual foi descontinuada. O excedente é calculado automaticamente."
            )

        if obj_in.adjustment_type == AdjustmentType.WAIVER:
            await self._validate_waiver_limit(session, user_id, obj_in.target_date, obj_in.amount_hours)

        adjustment = await self.repo.create(session, user_id=user_id, obj_in=obj_in)
        return await self._build_response(session, adjustment)

    @transactional
    async def create_manager_waiver(self, db: AsyncSession | None = None,
                                    waiver_in: AdjustmentWaiverCreate | None = None,
                              manager_id: int = 0) -> AdjustmentRequestResponse:
        session = db if db is not None else self.db
        assert session is not None
        assert waiver_in is not None
        if await async_user_repository.get(session, waiver_in.user_id) is None:
            raise UserNotFoundError(user_id=waiver_in.user_id)
        await self._validate_period_open(session, waiver_in.target_date)
        await self._validate_waiver_limit(session, waiver_in.user_id, waiver_in.target_date, waiver_in.amount_hours)

        adj_in = AdjustmentRequestCreate(
            adjustment_type=AdjustmentType.WAIVER,
            target_date=waiver_in.target_date,
            amount_hours=waiver_in.amount_hours,
            reason_text=waiver_in.reason_text
        )

        adjustment = await self.repo.create(session, user_id=waiver_in.user_id, obj_in=adj_in)
        adjustment = await self.repo.update_status(
            session, adjustment, AdjustmentStatus.APPROVED, manager_id, "Abonado manualmente pelo gestor"
        )
        await audit_service.async_log_change(session, manager_id, "CREATE_WAIVER", new_model=adjustment)
        return await self._build_response(session, adjustment)

    async def admin_delete_adjustment(self, db: AsyncSession | None = None, adjustment_id: int = 0, admin_id: int = 0,
                                      reason: str = "") -> None:
        await self.delete_adjustment(db=db, adjustment_id=adjustment_id, manager_id=admin_id, reason=reason)

    @transactional
    async def delete_adjustment(self, db: AsyncSession | None = None, adjustment_id: int = 0, manager_id: int = 0,
                                reason: str = "") -> None:
        session = db if db is not None else self.db
        assert session is not None
        await self.repo.lock(session, adjustment_id)
        request = await self.repo.get(session, adjustment_id)
        if not request:
            raise AdjustmentNotFoundError(adjustment_id=adjustment_id)
        await self._validate_period_open(session, request.target_date)

        if request.adjustment_type not in [AdjustmentType.EXTRA_TIME, AdjustmentType.WAIVER, AdjustmentType.DAILY_EXCESS]:
            raise InvalidAdjustmentTypeError(adjustment_type=str(request.adjustment_type))

        if request.status == AdjustmentStatus.APPROVED:
            await self._revert_adjustment_action(session, request, manager_id)

        old_data = serialize_model(request)
        await self.repo.soft_delete(session, adjustment_id, manager_id)
        await audit_service.async_log_change(
            session, manager_id, "DELETE_ADJUSTMENT", entity="ADJUSTMENT", entity_id=adjustment_id,
            old_model=old_data, new_data={"reason": reason}
        )

    async def upload_attachment(self, db: AsyncSession | None = None, request_id: int = 0,
                                file: UploadFile | None = None, user_id: int = 0):
        session = db if db is not None else self.db
        assert session is not None
        assert file is not None
        await self.repo.lock(session, request_id)
        request = await self.repo.get(session, request_id)
        if not request:
            raise AdjustmentNotFoundError("Solicitação de abono não encontrada.")

        if request.user_id != user_id:
            raise AdjustmentPermissionError("Acesso negado.")

        await self._validate_period_open(session, request.target_date)

        filename = (file.filename or "").lower()
        if "." not in filename:
            raise InvalidAdjustmentFilenameError("Nome de arquivo inválido.")

        file_ext = filename.split(".")[-1]
        allowed_extensions = {"pdf", "jpg", "jpeg", "png"}
        if file_ext not in allowed_extensions:
            raise InvalidAttachmentFormatError(
                "Formato inválido. Permitido apenas PDF, JPG ou PNG."
            )

        try:
            stored = await upload_storage.save(file, UploadCategory.ATTACHMENT)
        except DomainException as exc:
            if exc.status_code == 400:
                raise CorruptedAttachmentError(exc.detail) from exc
            raise
        try:
            async with unit_of_work(session):
                attachment = await self.repo.create_attachment(session, request_id, stored.relative_path, stored.content_type)
                await audit_service.async_log_change(
                    session, user_id, "UPLOAD_ATTACHMENT", entity="ADJUSTMENT", entity_id=request_id,
                    new_data={"file_name": stored.relative_path, "file_type": stored.content_type},
                )
            return attachment
        except BaseException:
            await session.rollback()
            await upload_storage.remove(stored)
            raise

    def _validate_supervisor_review(
        self, request: AdjustmentRequest, manager_id: int, reviewer_role: UserRole | None,
    ) -> None:
        if reviewer_role != UserRole.SUPERVISOR:
            return
        if request.user_id == manager_id:
            raise AdjustmentPermissionError("Supervisores não podem julgar seus próprios ajustes.")
        if request.status != AdjustmentStatus.PENDING:
            raise AdjustmentPermissionError("Supervisores não podem alterar decisões já registradas.")

    async def review_adjustment(
        self, request_id: int, manager_id: int, review: AdjustmentReviewRequest,
        reviewer_role: UserRole | None = None,
    ) -> AdjustmentRequestResponse:
        if review.status == AdjustmentStatus.APPROVED:
            return await self.approve_adjustment(
                request_id=request_id, manager_id=manager_id, comment=review.comment,
                approved_amount_hours=review.approved_amount_hours, reviewer_role=reviewer_role,
            )
        return await self.reject_adjustment(
            request_id=request_id, manager_id=manager_id, comment=review.comment,
            reviewer_role=reviewer_role,
        )

    @transactional
    async def approve_adjustment(self, db: AsyncSession | None = None, request_id: int = 0, manager_id: int = 0,
                           comment: str | None = None, approved_amount_hours: float | None = None,
                           reviewer_role: UserRole | None = None) -> AdjustmentRequestResponse:
        session = db if db is not None else self.db
        assert session is not None
        await self.repo.lock(session, request_id)
        request = await self.repo.get(session, request_id)
        if not request:
            raise AdjustmentNotFoundError(adjustment_id=request_id)
        await self._validate_period_open(session, request.target_date)
        self._validate_supervisor_review(request, manager_id, reviewer_role)

        if request.status == AdjustmentStatus.APPROVED and request.adjustment_type != AdjustmentType.DAILY_EXCESS:
            return await self._build_response(session, request)
        await self._validate_waiver_reactivation(session, request)
        old_data = serialize_model(request)
        if request.adjustment_type == AdjustmentType.WAIVER:
            if not request.attachments:
                raise WaiverAttachmentRequiredError("Para aprovar um abono, é obrigatório haver anexo.")
        elif request.adjustment_type == AdjustmentType.DAILY_EXCESS:
            if (approved_amount_hours is not None
                    and hours_to_minutes(approved_amount_hours) > (request.amount_minutes or 0)):
                raise ExcessApprovalLimitError()
            request.approved_amount_hours = approved_amount_hours
        elif request.adjustment_type != AdjustmentType.EXTRA_TIME:
            await self._execute_adjustment_action(session, request, manager_id)

        updated = await self.repo.update_status(session, request, AdjustmentStatus.APPROVED, manager_id, comment)
        await audit_service.async_log_change(
            session, manager_id, "APPROVE_ADJUSTMENT",
            old_model=old_data, new_model=updated,
            new_data={"comment": comment, "approved_amount_minutes": updated.approved_amount_minutes} if (comment or approved_amount_hours is not None) else None
        )
        return await self._build_response(session, updated)

    async def _execute_adjustment_action(self, db: AsyncSession, request: AdjustmentRequest, manager_id: int):
        await adjustment_action(request.adjustment_type).apply(db, request, manager_id)

    @transactional
    async def reject_adjustment(self, db: AsyncSession | None = None, request_id: int = 0, manager_id: int = 0,
                          comment: str | None = None, reviewer_role: UserRole | None = None) -> AdjustmentRequestResponse:
        session = db if db is not None else self.db
        assert session is not None
        await self.repo.lock(session, request_id)
        request = await self.repo.get(session, request_id)
        if not request:
            raise AdjustmentNotFoundError(adjustment_id=request_id)
        await self._validate_period_open(session, request.target_date)
        self._validate_supervisor_review(request, manager_id, reviewer_role)

        if request.status == AdjustmentStatus.APPROVED:
            await self._revert_adjustment_action(session, request, manager_id)

        old_data = serialize_model(request)
        updated = await self.repo.update_status(session, request, AdjustmentStatus.REJECTED, manager_id, comment)
        await audit_service.async_log_change(
            session, manager_id, "REJECT_ADJUSTMENT",
            old_model=old_data, new_model=updated,
            new_data={"comment": comment} if comment else None
        )
        return await self._build_response(session, updated)

    async def _revert_adjustment_action(self, db: AsyncSession, request: AdjustmentRequest, manager_id: int):
        await adjustment_action(request.adjustment_type).revert(db, request, manager_id)

    @transactional
    async def revert_adjustment_status(
        self,
        db: AsyncSession | None = None,
        request_id: int = 0,
        manager_id: int = 0,
        new_status: AdjustmentStatus | None = None,
        comment: str = "",
        approved_amount_minutes: int | None = None,
    ) -> AdjustmentRequestResponse:
        session = db if db is not None else self.db
        assert session is not None
        assert new_status is not None
        await self.repo.lock(session, request_id)
        request = await self.repo.get(session, request_id)
        if not request:
            raise AdjustmentNotFoundError(NOT_FOUND_MSG)

        await self._validate_period_open(session, request.target_date)

        old_status = request.status

        if old_status == new_status:
            return await self._build_response(session, request)
        await self._validate_waiver_reactivation(session, request)

        old_data = serialize_model(request)

        if request.adjustment_type == AdjustmentType.DAILY_EXCESS:
            if new_status == AdjustmentStatus.PENDING:
                request.approved_amount_minutes = None
            elif new_status == AdjustmentStatus.REJECTED:
                request.approved_amount_minutes = 0
            elif new_status == AdjustmentStatus.APPROVED:
                if approved_amount_minutes is None:
                    request.approved_amount_minutes = request.amount_minutes
                elif approved_amount_minutes < 0:
                    raise DomainException(
                        status_code=422,
                        detail="O tempo aprovado não pode ser negativo.",
                    )
                elif approved_amount_minutes > (request.amount_minutes or 0):
                    raise ExcessApprovalLimitError()
                else:
                    request.approved_amount_minutes = approved_amount_minutes

        if old_status == AdjustmentStatus.APPROVED and new_status in [AdjustmentStatus.PENDING,
                                                                      AdjustmentStatus.REJECTED]:
            await self._revert_adjustment_action(session, request, manager_id)

        elif (old_status in [AdjustmentStatus.PENDING, AdjustmentStatus.REJECTED]
              and new_status == AdjustmentStatus.APPROVED
              and request.adjustment_type not in [AdjustmentType.WAIVER, AdjustmentType.EXTRA_TIME,
                                                  AdjustmentType.DAILY_EXCESS]):
            await self._execute_adjustment_action(session, request, manager_id)

        updated = await self.repo.update_status(session, request, new_status, manager_id, comment)
        await audit_service.async_log_change(
            session, manager_id, "REVERT_ADJUSTMENT",
            old_model=old_data, new_model=updated,
            new_data={"comment": comment} if comment else None
        )
        return await self._build_response(session, updated)

    async def get_attachment_file_path(
            self, db: AsyncSession | None = None, adjustment_id: int = 0, current_user: User | None = None
    ) -> tuple[str, str]:
        session = db if db is not None else self.db
        assert session is not None
        assert current_user is not None
        adjustment = await self.repo.get(session, id=adjustment_id)
        if not adjustment:
            raise AdjustmentNotFoundError(adjustment_id=adjustment_id)

        is_manager = current_user.role in SUPERVISION_ROLES
        if adjustment.user_id != current_user.id and not is_manager:
            raise AdjustmentPermissionError("Acesso negado ao anexo.")

        if not adjustment.attachments:
            raise AdjustmentAttachmentNotFoundError("Nenhum anexo associado a este ajuste")

        attachment = adjustment.attachments[-1]
        safe_file_path = resolve_stored_file(attachment.file_path)
        if safe_file_path is None:
            raise AttachmentFileNotFoundError("Arquivo físico não encontrado no servidor")
        return str(safe_file_path), safe_file_path.name


adjustment_service = AdjustmentService()
