from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import BaseModel
from app.models.enums import ReviewAction

if TYPE_CHECKING:
    from app.models.invoice import Invoice
    from app.models.user import User


class Review(BaseModel):
    __tablename__ = "reviews"
    __table_args__ = (
        Index(
            "ix_reviews_invoice_version_created_at",
            "invoice_id",
            "invoice_version",
            "created_at",
        ),
    )

    invoice_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True),
        ForeignKey("invoices.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    reviewer_id: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    invoice_version: Mapped[int] = mapped_column(Integer, nullable=False)
    action: Mapped[ReviewAction] = mapped_column(
        Enum(
            ReviewAction,
            name="review_action",
            values_callable=lambda enum_type: [item.value for item in enum_type],
        ),
        nullable=False,
    )
    original_data: Mapped[Any | None] = mapped_column(JSONB)
    corrections: Mapped[Any | None] = mapped_column(JSONB)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    invoice: Mapped[Invoice] = relationship(back_populates="reviews")
    reviewer: Mapped[User] = relationship(
        back_populates="reviews",
        foreign_keys=[reviewer_id],
    )
