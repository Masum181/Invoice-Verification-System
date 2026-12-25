from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgreSQLUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import TimestampedModel
from app.models.enums import InvoiceStatus

if TYPE_CHECKING:
    from app.models.document import Document
    from app.models.invoice_item import InvoiceItem
    from app.models.review import Review
    from app.models.user import User
    from app.models.validation_result import ValidationResult
    from app.models.vendor import Vendor


class Invoice(TimestampedModel):
    __tablename__ = "invoices"
    __table_args__ = (
        Index("ix_invoices_vendor_invoice_number", "vendor_id", "invoice_number"),
        Index("ix_invoices_status_created_at", "status", "created_at"),
    )

    # Legacy invoices retain their original file snapshot without a Document.
    document_id: Mapped[UUID | None] = mapped_column(
        PostgreSQLUUID(as_uuid=True),
        ForeignKey("documents.id", name="fk_invoices_document_id", ondelete="RESTRICT"),
        unique=True,
    )
    document: Mapped[Document | None] = relationship(back_populates="invoice")
    vendor_id: Mapped[UUID | None] = mapped_column(
        PostgreSQLUUID(as_uuid=True),
        ForeignKey("vendors.id", ondelete="SET NULL"),
        index=True,
    )
    uploaded_by: Mapped[UUID] = mapped_column(
        PostgreSQLUUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    invoice_number: Mapped[str | None] = mapped_column(String(255))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str | None] = mapped_column(String(3))
    subtotal: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    tax: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    total: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    original_filename: Mapped[str] = mapped_column(String(1024), nullable=False)
    file_path: Mapped[str] = mapped_column(String(2048), nullable=False)
    file_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        index=True,
        nullable=False,
    )
    file_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(255), nullable=False)
    page_count: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[InvoiceStatus] = mapped_column(
        Enum(
            InvoiceStatus,
            name="invoice_status",
            values_callable=lambda enum_type: [item.value for item in enum_type],
        ),
        nullable=False,
        default=InvoiceStatus.UPLOADED,
    )
    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    extraction_model: Mapped[str | None] = mapped_column(String(255))
    processing_time_ms: Mapped[int | None] = mapped_column(Integer)
    model_cost: Mapped[Decimal | None] = mapped_column(Numeric(18, 8))
    error_message: Mapped[str | None] = mapped_column(Text)
    workflow_thread_id: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
    )
    version: Mapped[int] = mapped_column(nullable=False, default=1, server_default="1")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __mapper_args__: ClassVar[dict[str, Any]] = {"version_id_col": version}

    vendor: Mapped[Vendor | None] = relationship(back_populates="invoices")
    uploader: Mapped[User] = relationship(
        back_populates="uploaded_invoices",
        foreign_keys=[uploaded_by],
    )
    items: Mapped[list[InvoiceItem]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    validation_results: Mapped[list[ValidationResult]] = relationship(
        back_populates="invoice",
        passive_deletes="all",
    )
    reviews: Mapped[list[Review]] = relationship(
        back_populates="invoice",
        passive_deletes="all",
    )
