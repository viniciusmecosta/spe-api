from datetime import date, datetime
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.repository import AsyncBaseRepository
from app.database.unit_of_work import persist_changes
from app.features.payroll.payroll_models import PayrollClosure


def _closed_period_statement(first: date, last: date):
    period = tuple_(PayrollClosure.year, PayrollClosure.month)
    return (
        select(PayrollClosure)
        .where(
            period >= (first.year, first.month),
            period <= (last.year, last.month),
            PayrollClosure.deleted_at.is_(None),
            PayrollClosure.is_closed.is_(True),
        )
        .order_by(PayrollClosure.year, PayrollClosure.month)
        .limit(1)
    )


def _build_payroll_closure(
    obj_in: Any | None = None,
    month: int | None = None,
    year: int | None = None,
    user_id: int | None = None,
) -> PayrollClosure:
    if obj_in is not None:
        if isinstance(obj_in, PayrollClosure):
            return obj_in
        if isinstance(obj_in, dict):
            return PayrollClosure(**obj_in)
        return PayrollClosure(
            month=getattr(obj_in, "month", month),
            year=getattr(obj_in, "year", year),
            is_closed=True,
            closed_by_user_id=getattr(obj_in, "user_id", user_id),
        )
    return PayrollClosure(month=month, year=year, is_closed=True, closed_by_user_id=user_id)


class AsyncPayrollRepository(AsyncBaseRepository[PayrollClosure, Any, Any]):
    def __init__(self):
        super().__init__(PayrollClosure)

    async def create(
        self,
        db: AsyncSession,
        obj_in: Any | None = None,
        month: int | None = None,
        year: int | None = None,
        user_id: int | None = None,
        commit: bool = True,
    ) -> PayrollClosure:
        db_obj = _build_payroll_closure(obj_in, month, year, user_id)
        db.add(db_obj)
        if commit:
            await persist_changes(db)
            await db.refresh(db_obj)
        else:
            await db.flush()
        return db_obj

    async def get_by_month(self, db: AsyncSession, month: int, year: int) -> PayrollClosure | None:
        stmt = (
            select(PayrollClosure)
            .where(
                PayrollClosure.month == month,
                PayrollClosure.year == year,
                PayrollClosure.deleted_at.is_(None),
                PayrollClosure.is_closed.is_(True),
            )
            .order_by(PayrollClosure.id.desc())
        )
        return (await db.scalars(stmt)).first()

    async def get_first_closed_in_range(self, db: AsyncSession, first: date, last: date) -> PayrollClosure | None:
        return (await db.scalars(_closed_period_statement(first, last))).first()

    async def get_closed_periods(
        self, db: AsyncSession, periods: list[tuple[int, int]]
    ) -> set[tuple[int, int]]:
        if not periods:
            return set()
        unique_periods = list(dict.fromkeys((int(y), int(m)) for y, m in periods))
        stmt = select(PayrollClosure.year, PayrollClosure.month).where(
            PayrollClosure.is_closed.is_(True),
            PayrollClosure.deleted_at.is_(None),
            tuple_(PayrollClosure.year, PayrollClosure.month).in_(unique_periods),
        )
        rows = (await db.execute(stmt)).all()
        return {(int(y), int(m)) for y, m in rows}

    async def get_all(self, db: AsyncSession, year: int | None = None) -> list[PayrollClosure]:
        stmt = select(PayrollClosure).where(PayrollClosure.deleted_at.is_(None))
        if year:
            stmt = stmt.where(PayrollClosure.year == year)
        stmt = stmt.order_by(
            PayrollClosure.year.desc(),
            PayrollClosure.month.desc(),
        )
        result = await db.scalars(stmt)
        return list(result.all())

    async def delete(self, db: AsyncSession, month: int, year: int, user_id: int, observation: str):
        stmt = select(PayrollClosure).where(
            PayrollClosure.month == month,
            PayrollClosure.year == year,
            PayrollClosure.deleted_at.is_(None),
        )
        result = await db.scalars(stmt)
        record = result.first()
        if record:
            record.deleted_at = datetime.now()
            record.deleted_by = user_id
            record.reopen_observation = observation
            await persist_changes(db)


async_payroll_repository = AsyncPayrollRepository()
