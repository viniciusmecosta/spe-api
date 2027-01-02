from datetime import date
from typing import Any

from sqlalchemy import and_, case, delete, desc, exists, extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.sql.elements import ColumnElement

from app.database.repository import AsyncBaseRepository
from app.database.unit_of_work import persist_changes
from app.features.adjustments.adjustment_models import (
    AdjustmentAttachment,
    AdjustmentRequest,
    get_local_time,
)
from app.features.adjustments.adjustment_schemas import AdjustmentRequestCreate
from app.features.users.user_models import User
from app.shared.enums import TRACKED_ROLES, AdjustmentStatus, AdjustmentType


def _build_adjustment_model(obj_in: AdjustmentRequestCreate, user_id: int | None = None) -> AdjustmentRequest:
    target_user_id = user_id if user_id is not None else getattr(obj_in, "user_id", None)
    return AdjustmentRequest(
        user_id=target_user_id,
        adjustment_type=obj_in.adjustment_type,
        record_type=obj_in.record_type,
        target_date=obj_in.target_date,
        time=obj_in.time,
        amount_hours=obj_in.amount_hours,
        reason_text=obj_in.reason_text,
    )


def _build_adjustments_stmt(
    *,
    user_id: int | None = None,
    hide_pending_daily_excess: bool = False,
    adjustment_type: AdjustmentType | None = None,
    skip: int = 0,
    limit: int = 100,
    month: int | None = None,
    year: int | None = None,
    status: str | None = None,
    order_by: str = "created_at",
    order_direction: str = "desc",
):
    stmt = (
        select(AdjustmentRequest)
        .options(
            selectinload(AdjustmentRequest.user),
            selectinload(AdjustmentRequest.manager),
            selectinload(AdjustmentRequest.attachments),
        )
        .where(AdjustmentRequest.deleted_at.is_(None))
    )
    if user_id is not None:
        stmt = stmt.where(AdjustmentRequest.user_id == user_id)
    if hide_pending_daily_excess:
        stmt = stmt.where(
            ~and_(
                AdjustmentRequest.adjustment_type == AdjustmentType.DAILY_EXCESS,
                AdjustmentRequest.status == AdjustmentStatus.PENDING,
            )
        )
    if adjustment_type is not None:
        stmt = stmt.where(AdjustmentRequest.adjustment_type == adjustment_type)
    if month and year:
        stmt = stmt.where(
            func.extract("month", AdjustmentRequest.target_date) == month,
            func.extract("year", AdjustmentRequest.target_date) == year,
        )
    elif year:
        stmt = stmt.where(func.extract("year", AdjustmentRequest.target_date) == year)

    if status:
        if status.upper() == "NOT_PENDING":
            stmt = stmt.where(AdjustmentRequest.status != AdjustmentStatus.PENDING)
        else:
            stmt = stmt.where(AdjustmentRequest.status == AdjustmentStatus(status.upper()))

    order_column = (
        AdjustmentRequest.target_date
        if order_by == "target_date"
        else func.coalesce(AdjustmentRequest.reviewed_at, AdjustmentRequest.created_at)
    )
    stmt = stmt.order_by(desc(order_column) if order_direction == "desc" else order_column)
    return stmt.offset(skip).limit(limit)


class AsyncAdjustmentRepository(AsyncBaseRepository[AdjustmentRequest, AdjustmentRequestCreate, Any]):
    def __init__(self):
        super().__init__(AdjustmentRequest)

    async def create(
        self,
        db: AsyncSession,
        obj_in: AdjustmentRequestCreate | None = None,
        user_id: int | None = None,
    ) -> AdjustmentRequest:
        assert obj_in is not None
        db_obj = _build_adjustment_model(obj_in, user_id)
        db.add(db_obj)
        await persist_changes(db)
        refreshed = await self.get(db, db_obj.id)
        return refreshed if refreshed else db_obj

    async def get(self, db: AsyncSession, id: Any) -> AdjustmentRequest | None:
        stmt = (
            select(AdjustmentRequest)
            .options(
                selectinload(AdjustmentRequest.user),
                selectinload(AdjustmentRequest.manager),
                selectinload(AdjustmentRequest.attachments),
            )
            .execution_options(populate_existing=True)
            .where(
                AdjustmentRequest.id == id,
                AdjustmentRequest.deleted_at.is_(None),
            )
        )
        result = await db.scalars(stmt)
        return result.first()

    async def lock(self, db: AsyncSession, id: int) -> None:
        await db.execute(select(AdjustmentRequest.id).where(AdjustmentRequest.id == id).with_for_update())

    async def lock_waivers(self, db: AsyncSession, user_id: int, target_date: date) -> None:
        from sqlalchemy import text
        if db.get_bind().dialect.name == 'postgresql':
            key = f'waiver:{user_id}:{target_date.isoformat()}'
            await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))'), {'scope': key})

    async def get_all_by_user(
        self,
        db: AsyncSession,
        user_id: int,
        skip: int = 0,
        limit: int = 100,
        month: int | None = None,
        year: int | None = None,
        status: str | None = None,
        order_by: str = "created_at",
        order_direction: str = "desc",
        adjustment_type: AdjustmentType | None = None,
    ) -> list[AdjustmentRequest]:
        stmt = _build_adjustments_stmt(
            user_id=user_id,
            hide_pending_daily_excess=True,
            adjustment_type=adjustment_type,
            skip=skip,
            limit=limit,
            month=month,
            year=year,
            status=status,
            order_by=order_by,
            order_direction=order_direction,
        )
        result = await db.scalars(stmt)
        return list(result.all())

    async def get_all(
        self,
        db: AsyncSession,
        skip: int = 0,
        limit: int = 100,
        month: int | None = None,
        year: int | None = None,
        status: str | None = None,
        order_by: str = "created_at",
        order_direction: str = "desc",
        target_user_id: int | None = None,
        adjustment_type: AdjustmentType | None = None,
    ) -> list[AdjustmentRequest]:
        stmt = _build_adjustments_stmt(
            user_id=target_user_id,
            hide_pending_daily_excess=False,
            adjustment_type=adjustment_type,
            skip=skip,
            limit=limit,
            month=month,
            year=year,
            status=status,
            order_by=order_by,
            order_direction=order_direction,
        )
        result = await db.scalars(stmt)
        return list(result.all())

    async def get_summary_by_user(
        self,
        db: AsyncSession,
        *,
        adjustment_type: AdjustmentType | None = None,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        subq_conditions: list[ColumnElement[bool]] = [AdjustmentRequest.deleted_at.is_(None)]
        if adjustment_type is not None:
            subq_conditions.append(AdjustmentRequest.adjustment_type == adjustment_type)

        agg_subq = (
            select(
                AdjustmentRequest.user_id.label("user_id"),
                func.sum(
                    case((AdjustmentRequest.status == AdjustmentStatus.PENDING, 1), else_=0)
                ).label("pending_count"),
                func.sum(
                    case((AdjustmentRequest.status != AdjustmentStatus.PENDING, 1), else_=0)
                ).label("history_count"),
                func.min(
                    case(
                        (AdjustmentRequest.status == AdjustmentStatus.PENDING, AdjustmentRequest.target_date),
                        else_=None,
                    )
                ).label("oldest_pending_date"),
            )
            .where(*subq_conditions)
            .group_by(AdjustmentRequest.user_id)
            .subquery()
        )

        pending_col = func.coalesce(agg_subq.c.pending_count, 0)
        history_col = func.coalesce(agg_subq.c.history_count, 0)
        oldest_col = agg_subq.c.oldest_pending_date
        user_name_col = func.coalesce(User.name, "Desconhecido")

        stmt = (
            select(
                User.id.label("user_id"),
                user_name_col.label("user_name"),
                pending_col.label("pending_count"),
                history_col.label("history_count"),
                oldest_col.label("oldest_pending_date"),
            )
            .outerjoin(agg_subq, agg_subq.c.user_id == User.id)
            .where(User.role.in_(TRACKED_ROLES))
        )

        if not include_inactive:
            stmt = stmt.where(or_(User.is_active.is_(True), pending_col > 0))

        stmt = stmt.order_by(
            pending_col.desc(),
            oldest_col.asc().nullslast(),
            user_name_col.asc(),
            User.id.asc(),
        )

        rows = (await db.execute(stmt)).mappings().all()
        return [
            {
                "user_id": int(row["user_id"]),
                "user_name": row["user_name"],
                "pending_count": int(row["pending_count"]),
                "history_count": int(row["history_count"]),
                "oldest_pending_date": row["oldest_pending_date"],
            }
            for row in rows
        ]

    async def count_pending(self, db: AsyncSession, from_date: date | None = None) -> int:
        stmt = (
            select(func.count())
            .select_from(AdjustmentRequest)
            .where(
                AdjustmentRequest.status == AdjustmentStatus.PENDING,
                AdjustmentRequest.deleted_at.is_(None),
            )
        )
        if from_date:
            stmt = stmt.where(AdjustmentRequest.target_date >= from_date)
        result = await db.scalar(stmt)
        return result or 0

    async def has_pending_in_month(self, db: AsyncSession, month: int, year: int) -> bool:
        return bool(await db.scalar(select(exists().where(
            AdjustmentRequest.status == AdjustmentStatus.PENDING,
            AdjustmentRequest.deleted_at.is_(None),
            extract("month", AdjustmentRequest.target_date) == month,
            extract("year", AdjustmentRequest.target_date) == year,
        ))))

    async def get_waivers_by_user_and_date(
            self, db: AsyncSession, user_id: int, target_date: date
    ) -> list[AdjustmentRequest]:
        stmt = (
            select(AdjustmentRequest)
            .options(
                selectinload(AdjustmentRequest.user),
                selectinload(AdjustmentRequest.manager),
                selectinload(AdjustmentRequest.attachments),
            )
            .where(
                and_(
                    AdjustmentRequest.user_id == user_id,
                    AdjustmentRequest.target_date == target_date,
                    AdjustmentRequest.adjustment_type == AdjustmentType.WAIVER,
                    AdjustmentRequest.status.in_([AdjustmentStatus.PENDING, AdjustmentStatus.APPROVED]),
                    AdjustmentRequest.deleted_at.is_(None),
                )
            )
        )
        result = await db.scalars(stmt)
        return list(result.all())

    async def update_status(
            self,
            db: AsyncSession,
            db_obj: AdjustmentRequest,
            status: AdjustmentStatus,
            manager_id: int,
            comment: str | None = None,
    ) -> AdjustmentRequest:
        db_obj.status = status
        db_obj.manager_id = manager_id
        db_obj.manager_comment = comment
        db_obj.reviewed_at = get_local_time()
        db.add(db_obj)
        await persist_changes(db)
        refreshed = await self.get(db, db_obj.id)
        return refreshed if refreshed else db_obj

    async def create_attachment(
            self, db: AsyncSession, request_id: int, file_path: str, file_type: str
    ) -> AdjustmentAttachment:
        db_attachment = AdjustmentAttachment(
            adjustment_request_id=request_id,
            file_path=file_path,
            file_type=file_type,
        )
        db.add(db_attachment)
        await persist_changes(db)
        await db.refresh(db_attachment)
        return db_attachment

    async def soft_delete(self, db: AsyncSession, id: int, user_id: int):
        db_obj = await self.get(db, id)
        if db_obj:
            db_obj.deleted_at = get_local_time()
            db_obj.deleted_by = user_id
            db.add(db_obj)
            await persist_changes(db)

    async def delete(self, db: AsyncSession, id: int):
        db_obj = await self.get(db, id)
        if db_obj is None:
            return
        await db.execute(delete(AdjustmentAttachment).where(AdjustmentAttachment.adjustment_request_id == id))
        await db.delete(db_obj)
        await persist_changes(db)


async_adjustment_repository = AsyncAdjustmentRepository()
