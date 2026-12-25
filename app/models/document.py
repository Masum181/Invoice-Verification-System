from __future__ import annotations

import uuid
from enum import Enum
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, ForeignKey, String, Text
from sqlalchemy import Enum as SQLAlchemyEnum
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TimestampedModel

if TYPE_CHECKING:
    from app.models.invoice import Invoice
    from app.models.user import User


class DocumentStatus(str, Enum):
    UPLOADED = "uploaded"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    ARCHIVED = "archived"


class Document(TimestampedModel):
    __tablename__ = "documents"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True
    )

    owner: Mapped[User] = relationship(back_populates="documents")
    invoice: Mapped[Invoice | None] = relationship(
        back_populates="document", passive_deletes="all"
    )

    # File information
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)

    object_name: Mapped[str] = mapped_column(  # minio object path key
        String(500), nullable=False, unique=True
    )

    bucket_name: Mapped[str] = mapped_column(  # minio bucket name
        String(100), nullable=False
    )

    file_extension: Mapped[str] = mapped_column(String(20), nullable=False)

    mime_type: Mapped[str] = mapped_column(  # file type
        String(100), nullable=False
    )

    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)

    checksum_sha256: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )

    # Processing information
    status: Mapped[DocumentStatus] = mapped_column(
        SQLAlchemyEnum(
            DocumentStatus,
            name="document_status",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
        default=DocumentStatus.UPLOADED,
        server_default=DocumentStatus.UPLOADED.value,
    )

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    metadata_: Mapped[dict] = mapped_column(
        "metadata", JSONB, default=dict, nullable=False
    )
