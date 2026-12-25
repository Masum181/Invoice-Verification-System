from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User, UserSession
from app.repositories.base_repo import add_data


async def get_user(db: AsyncSession, *, email: str) -> User | None:
    return await db.scalar(select(User).where(User.email == email.strip().lower()))


async def create_user(db: AsyncSession, data: dict) -> User:
    return await add_data(db, User, data)


async def create_session(db: AsyncSession, data: dict) -> UserSession:
    return await add_data(db, UserSession, data)


async def active_session(
    db: AsyncSession,
    user_id: UUID,
    session_id: UUID,
    now: datetime,
    *,
    lock: bool = False,
):
    stmt = (
        select(UserSession, User)
        .join(UserSession.user)
        .where(
            UserSession.id == session_id,
            UserSession.user_id == user_id,
            UserSession.is_revoked.is_(False),
            UserSession.expires_at > now,
            User.is_active.is_(True),
        )
    )
    if lock:
        # Serialize refresh and logout so only one request can consume a token.
        stmt = stmt.with_for_update(of=UserSession).execution_options(
            populate_existing=True
        )
    return (await db.execute(stmt)).one_or_none()


async def revoke_all(db: AsyncSession, user_id: UUID) -> None:
    await db.execute(
        update(UserSession)
        .where(UserSession.user_id == user_id, UserSession.is_revoked.is_(False))
        .values(is_revoked=True)
    )
