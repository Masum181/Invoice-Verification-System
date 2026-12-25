from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.access_token import ACCESS_TTL, REFRESH_TTL, unauthorized
from app.core.outh2 import get_current_user
from app.db.base import get_db
from app.models import User
from app.schemas.security import RefreshTokenRequest, TokenResponse
from app.services import user_service

router = APIRouter(prefix="/auth", tags=["authentication"])
DB = Annotated[AsyncSession, Depends(get_db)]
AUTH_PATH = "/api/v1/auth"


def _cookies(response: Response, tokens: TokenResponse | None = None) -> None:
    response.headers["Cache-Control"] = "no-store"
    for key, path, ttl in [
        ("access_token", "/", ACCESS_TTL),
        ("refresh_token", AUTH_PATH, REFRESH_TTL),
    ]:
        if tokens is None:
            response.delete_cookie(
                key, path=path, secure=True, httponly=True, samesite="strict"
            )
        else:
            response.set_cookie(
                key,
                getattr(tokens, key),
                max_age=int(ttl.total_seconds()),
                path=path,
                secure=True,
                httponly=True,
                samesite="strict",
            )


def _refresh_token(request: Request, payload: RefreshTokenRequest | None = None) -> str:
    token = payload.refresh_token if payload else request.cookies.get("refresh_token")
    if not token:
        raise unauthorized()
    return token


@router.post("/login")
async def login(
    request: Request,
    response: Response,
    db: DB,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
) -> TokenResponse:
    tokens = await user_service.login(
        db, request, form_data.username, form_data.password
    )
    _cookies(response, tokens)
    return tokens


@router.post("/refresh")
async def refresh(
    response: Response, db: DB, token: Annotated[str, Depends(_refresh_token)]
) -> TokenResponse:
    tokens = await user_service.refresh(db, token)
    _cookies(response, tokens)
    return tokens


@router.post("/logout")
async def logout(
    response: Response, db: DB, token: Annotated[str, Depends(_refresh_token)]
):
    await user_service.logout(db, token)
    _cookies(response)
    return {"message": "Logged out successfully"}


@router.post("/logout-all")
async def logout_all(
    response: Response, db: DB, current_user: Annotated[User, Depends(get_current_user)]
):
    await user_service.logout_all(db, current_user.id)
    _cookies(response)
    return {"message": "Logged out from all devices"}
