from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, HTTPException
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_token import unauthorized, verify_token
from app.db.base import get_db
from app.models.user import User
from app.repositories.user_repositories import active_session

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


async def get_current_user(
    token: Annotated[str, Depends(oauth2_scheme)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> User:
    user_id, session_id = verify_token(token, "access")
    record = await active_session(db, user_id, session_id, datetime.now(UTC))
    if record is None:
        raise unauthorized()
    return record[1]


def require_role(*roles: str):
    async def dependency(
        current_user: Annotated[User, Depends(get_current_user)],
    ) -> User:
        if current_user.role not in roles:
            raise HTTPException(403, "Insufficient role")
        return current_user

    return dependency
