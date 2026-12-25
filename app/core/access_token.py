from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid4

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from jose import JWTError, jwt

from app.core.config import settings
from app.schemas.security import TokenResponse

ACCESS_TTL = timedelta(minutes=30)
REFRESH_TTL = timedelta(days=2)
fernet = Fernet(settings.ENCRYPTION_KEY)
Purpose = Literal["access", "refresh"]


def unauthorized() -> HTTPException:
    return HTTPException(
        401, "Invalid or expired credentials", headers={"WWW-Authenticate": "Bearer"}
    )


def refresh_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def issue_tokens(
    user_id: UUID, session_id: UUID, now: datetime
) -> tuple[TokenResponse, datetime]:
    def encode(purpose: Purpose, expires_at: datetime) -> str:
        signed = jwt.encode(
            {
                "sub": str(user_id),
                "sid": str(session_id),
                "purpose": purpose,
                "jti": str(uuid4()),
                "exp": expires_at,
            },
            settings.SECRET_KEY,
            algorithm=settings.ALGORITHM,
        )
        return fernet.encrypt(signed.encode()).decode()

    expires_at = now + REFRESH_TTL
    return TokenResponse(
        access_token=encode("access", now + ACCESS_TTL),
        refresh_token=encode("refresh", expires_at),
    ), expires_at


def verify_token(token: str, purpose: Purpose) -> tuple[UUID, UUID]:
    if not token or len(token) > 8192:
        raise unauthorized()
    try:
        signed = fernet.decrypt(token.encode()).decode()
        claims = jwt.decode(
            signed,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
            options={"require_exp": True, "require_sub": True},
        )
        if (
            claims.get("purpose") != purpose
            or claims["exp"] <= datetime.now(UTC).timestamp()
        ):
            raise unauthorized()
        return UUID(claims["sub"]), UUID(str(claims["sid"]))
    except (InvalidToken, JWTError, ValueError, TypeError, KeyError) as exc:
        raise unauthorized() from exc
