from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from app.core.database import AsyncSessionLocal


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncIterator[AsyncSession]:
    """Services commit completed operations. Closing rolls back unfinished work."""
    async with AsyncSessionLocal() as session:
        yield session
