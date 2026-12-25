"""Public invoice fields. Raw workflow state and storage identifiers stay internal."""

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import InvoiceStatus, ValidationSeverity, ValidationStatus
from app.schemas.base import PaginationMeta


class InvoiceSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)
    invoice_id: UUID = Field(validation_alias="id")
    version: int
    status: InvoiceStatus
    original_filename: str
    invoice_number: str | None
    invoice_date: date | None
    currency: str | None
    total: Decimal | None
    created_at: datetime


class InvoicePage(BaseModel):
    items: list[InvoiceSummary]
    pagination: PaginationMeta


class LineItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    line_number: int
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


class InvoiceCheck(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    invoice_version: int
    rule: str
    status: ValidationStatus
    severity: ValidationSeverity
    message: str | None


class InvoiceDetail(InvoiceSummary):
    vendor_name: str | None
    due_date: date | None
    subtotal: Decimal | None
    tax: Decimal | None
    page_count: int | None
    processed_at: datetime | None
    approved_at: datetime | None
    items: list[LineItem]
    validation_results: list[InvoiceCheck]


class InvoiceMetrics(BaseModel):
    total: int
    by_status: dict[InvoiceStatus, int]
    average_processing_time_ms: float | None
