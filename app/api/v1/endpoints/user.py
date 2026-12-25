from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import get_db
from app.schemas.user import ResponseUser
from app.schemas.user import User as UserSchema
from app.services import user_service

router = APIRouter(prefix="/users", tags=["users"])


@router.post(
    "/register", response_model=ResponseUser, status_code=status.HTTP_201_CREATED
)
async def create_user(
    payload: UserSchema, db: Annotated[AsyncSession, Depends(get_db)]
):
    # Check if user with the same email already exists
    response = await user_service.create_new_user(db, payload)
    return response
