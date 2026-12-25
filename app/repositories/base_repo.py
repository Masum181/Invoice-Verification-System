from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Generic, TypeVar

from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

T = TypeVar("T")


class BaseGeneric(Generic[T]):
    """
    Generic async repository.

    IMPORTANT — Unit of Work contract:
    This repository NEVER commits or rolls back the transaction.
    It only `add`s / `flush`es. The calling service (or a UnitOfWork
    context manager) owns the transaction boundary and is responsible
    for `commit()` / `rollback()`. This lets a service compose multiple
    repository calls (e.g. save invoice + write outbox
    event) into a single atomic transaction.

    `flush()` is used instead of `commit()` where a generated PK or
    server-side default is needed before continuing — flush pushes SQL
    to the DB within the current transaction without ending it.
    """

    def __init__(self, model: type[T], db: AsyncSession):
        self.model = model
        self.db = db

    # ==========================================================
    # Query Builder
    # ==========================================================

    def query(self) -> Select:
        return select(self.model)

    def build_query(
        self,
        *,
        filters: Sequence[Any] | None = None,
        filter_by: dict | None = None,
        joins: Sequence[Any] | None = None,
        outer_joins: Sequence[Any] | None = None,
        options: Sequence[Any] | None = None,
        order_by: Sequence[Any] | None = None,
        group_by: Sequence[Any] | None = None,
        having: Sequence[Any] | None = None,
        distinct: bool = False,
        offset: int | None = None,
        limit: int | None = None,
        with_for_update: bool = False,
        skip_locked: bool = False,
        nowait: bool = False,
    ) -> Select:
        query = self.query()

        if joins:
            for join in joins:
                query = query.join(join)

        if outer_joins:
            for join in outer_joins:
                query = query.outerjoin(join)

        if options:
            query = query.options(*options)

        if filters:
            query = query.filter(*filters)

        if filter_by:
            query = query.filter_by(**filter_by)

        if group_by:
            query = query.group_by(*group_by)

        if having:
            query = query.having(*having)

        if order_by:
            query = query.order_by(*order_by)

        if distinct:
            query = query.distinct()

        if offset is not None:
            query = query.offset(offset)

        if limit is not None:
            query = query.limit(limit)

        # Row locking — use for invoice transitions, outbox
        # claiming, or any read-then-write step that must not race.
        # skip_locked is useful for worker/queue-style claiming where you
        # want to skip rows another transaction already holds rather than
        # block on them.
        if with_for_update:
            query = query.with_for_update(
                nowait=nowait,
                skip_locked=skip_locked,
            )

        return query

    # ==========================================================
    # CREATE
    # ==========================================================

    async def create(self, **kwargs) -> T:
        obj = self.model(**kwargs)
        self.db.add(obj)
        await self.db.flush()
        return obj

    async def bulk_create(self, objects: list[dict]) -> list[T]:
        instances = [self.model(**obj) for obj in objects]
        self.db.add_all(instances)
        await self.db.flush()
        return instances

    # ==========================================================
    # READ
    # ==========================================================

    async def get_by_id(self, id: Any, *, options=None) -> T | None:
        query = self.query().where(self.model.id == id)

        if options:
            query = query.options(*options)

        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def get_by_id_for_update(
        self, id: Any, *, skip_locked: bool = False, nowait: bool = False
    ) -> T | None:
        """Fetch a row with FOR UPDATE lock — use for invoice transitions,
        outbox claiming, or any read-modify-write under concurrency."""
        query = (
            self.query()
            .where(self.model.id == id)
            .with_for_update(nowait=nowait, skip_locked=skip_locked)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def first(self, **kwargs) -> T | None:
        result = await self.db.execute(self.build_query(**kwargs))
        return result.scalars().first()

    async def one(self, **kwargs) -> T:
        result = await self.db.execute(self.build_query(**kwargs))
        return result.scalars().one()

    async def one_or_none(self, **kwargs) -> T | None:
        result = await self.db.execute(self.build_query(**kwargs))
        return result.scalars().one_or_none()

    async def all(self, **kwargs) -> list[T]:
        result = await self.db.execute(self.build_query(**kwargs))
        return list(result.scalars().all())

    async def paginate(
        self,
        *,
        page: int = 1,
        per_page: int = 20,
        **kwargs,
    ) -> list[T]:
        kwargs["offset"] = (page - 1) * per_page
        kwargs["limit"] = per_page
        return await self.all(**kwargs)

    async def count(self, **kwargs) -> int:
        # Drop order_by/offset/limit — irrelevant (and invalid) for a count query
        kwargs.pop("order_by", None)
        kwargs.pop("offset", None)
        kwargs.pop("limit", None)

        base_query = self.build_query(**kwargs).order_by(None)
        count_query = select(func.count()).select_from(base_query.subquery())

        result = await self.db.execute(count_query)
        return result.scalar_one()

    async def exists(self, **kwargs) -> bool:
        kwargs["limit"] = 1
        result = await self.db.execute(self.build_query(**kwargs))
        return result.scalars().first() is not None

    # ==========================================================
    # UPDATE
    # ==========================================================

    async def update(self, obj: T, **kwargs) -> T:
        for key, value in kwargs.items():
            setattr(obj, key, value)

        await self.db.flush()
        return obj

    # ==========================================================
    # DELETE
    # ==========================================================

    async def delete(self, obj: T) -> None:
        await self.db.delete(obj)
        await self.db.flush()

    async def delete_by_id(self, id: Any) -> bool:
        obj = await self.get_by_id(id)

        if obj is None:
            return False

        await self.db.delete(obj)
        await self.db.flush()
        return True

    async def bulk_delete(self, **kwargs) -> int:
        """Delete matching rows without loading them into memory first."""
        filters = kwargs.get("filters")
        filter_by = kwargs.get("filter_by")

        if not filters and not filter_by:
            raise ValueError("bulk_delete requires filters")
        stmt = sa_delete(self.model)

        if filters:
            stmt = stmt.where(*filters)
        if filter_by:
            stmt = stmt.filter_by(**filter_by)

        result = await self.db.execute(stmt)
        await self.db.flush()
        return result.rowcount

    # ==========================================================
    # SESSION-LEVEL HELPERS
    # (transaction boundaries stay owned by the caller / UnitOfWork)
    # ==========================================================

    def add(self, obj: T) -> None:
        self.db.add(obj)

    def add_all(self, objs: Sequence[T]) -> None:
        self.db.add_all(objs)

    async def flush(self) -> None:
        await self.db.flush()

    async def refresh(self, obj: T) -> None:
        await self.db.refresh(obj)


async def add_data(db, model, data):
    return await BaseGeneric(model, db).create(**data)
