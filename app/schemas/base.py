from datetime import datetime
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PaginationMeta(BaseModel):
    page: int
    per_page: int
    returned_items: int | None = None
    total_items: int
    total_pages: int
    has_next: bool
    has_previous: bool


class SortMeta(BaseModel):
    field: str | None = None
    direction: str | None = None


class WarningMessage(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class Meta(BaseModel):
    request_id: str | None = None
    timestamp: datetime
    pagination: PaginationMeta | None = None
    sort: SortMeta | None = None
    filters: dict[str, Any] | None = None


class ErrorDetail(BaseModel):
    code: str
    field: str | None = None
    message: str


class BaseResponse(BaseModel, Generic[T]):
    status: int = Field(description="status code of the request")
    success: bool = Field(description="success of the request")
    message: str = Field(description="message of the status")
    lang: str = Field(description="language which you are return")
    data: list[dict | None]
    warnings: WarningMessage | None = None
    meta: Meta


class ErrorResponse(BaseModel):
    success: bool = False
    message: str
    errors: list[ErrorDetail] = Field(default_factory=list)
    meta: Meta | None = None
