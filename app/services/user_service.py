from datetime import UTC, datetime
from ipaddress import ip_address
from secrets import compare_digest
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.access_token import (
    issue_tokens,
    refresh_digest,
    unauthorized,
    verify_token,
)
from app.core.context import get_request_id
from app.core.hashing import Hash
from app.models import UserRole, UserSession
from app.repositories import user_repositories as users
from app.schemas.base import Meta
from app.schemas.security import TokenResponse
from app.schemas.user import ResponseUser, ShowUser, User


async def create_new_user(db: AsyncSession, payload: User) -> ResponseUser:
    if await users.get_user(db, email=payload.email):
        raise HTTPException(409, "Email already registered")
    user = await users.create_user(
        db,
        {
            "full_name": payload.full_name,
            "email": payload.email,
            "password_hash": await run_in_threadpool(
                Hash.hash, payload.password.get_secret_value()
            ),
            "role": UserRole.ACCOUNTS_OFFICER,
        },
    )
    response = ResponseUser(
        status=201,
        success=True,
        message="User created successfully",
        lang="en",
        data=ShowUser.model_validate(user),
        meta=Meta(request_id=get_request_id(), timestamp=datetime.now(UTC)),
    )
    await db.commit()
    return response


async def login(
    db: AsyncSession, request: Request, email: str, password: str
) -> TokenResponse:
    user = await users.get_user(db, email=email)
    if (
        not user
        or not user.is_active
        or not await run_in_threadpool(Hash.verify, user.password_hash, password)
    ):
        raise unauthorized()
    now = datetime.now(UTC)
    session_id = uuid4()
    tokens, expires_at = issue_tokens(user.id, session_id, now)
    try:
        address = str(ip_address(request.client.host)) if request.client else None
    except ValueError:
        address = None
    await users.create_session(
        db,
        {
            "id": session_id,
            "user_id": user.id,
            "refresh_token": refresh_digest(tokens.refresh_token),
            "expires_at": expires_at,
            "last_used_at": now,
            "ip_address": address,
            "user_agent": request.headers.get("user-agent"),
        },
    )
    await db.commit()
    return tokens


async def _consume_refresh(db: AsyncSession, token: str) -> UserSession:
    user_id, session_id = verify_token(token, "refresh")
    record = await users.active_session(
        db, user_id, session_id, datetime.now(UTC), lock=True
    )
    if not record or not compare_digest(record[0].refresh_token, refresh_digest(token)):
        raise unauthorized()
    return record[0]


async def refresh(db: AsyncSession, token: str) -> TokenResponse:
    session = await _consume_refresh(db, token)
    now = datetime.now(UTC)
    tokens, session.expires_at = issue_tokens(session.user_id, session.id, now)
    session.refresh_token = refresh_digest(tokens.refresh_token)
    session.last_used_at = now
    await db.commit()
    return tokens


async def logout(db: AsyncSession, token: str) -> None:
    session = await _consume_refresh(db, token)
    session.is_revoked = True
    await db.commit()


async def logout_all(db: AsyncSession, user_id: UUID) -> None:
    await users.revoke_all(db, user_id)
    await db.commit()
