from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)

JSON = dict[str, Any]
CheckStatus = Literal["passed", "failed", "inconclusive"]


class InvoiceInput(TypedDict):
    invoice_id: str


class InvoiceState(InvoiceInput, total=False):
    # Invoice metadata
    version: int
    bucket_name: str
    file_path: str
    file_hash: str

    # Document processing
    processed_pages: list[str]
    document_quality: JSON

    # AI extraction
    raw_extraction: JSON | None
    normalized_data: JSON | None
    extraction_attempts: int
    extraction_retryable: bool
    schema_valid: bool
    schema_error: str | None

    # Verification
    vendor_match: JSON
    validation_results: list[JSON]
    duplicate_results: JSON
    approval_policy: JSON

    # Decision
    decision: str
    explanation: str

    # Human review
    review_cycle: str | None
    review_id: str | None
    review_action: Literal["approve", "correct", "reject"] | None
    review_attempts: int
    reviewer_role: Literal["accounts_officer", "manager"] | None
    manual_approval_override: bool

    # Final result
    terminal_status: str | None
    final_status: str | None


class InvoiceItemSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None

    @field_validator(
        "quantity",
        "unit_price",
        "amount",
        mode="before",
    )
    @classmethod
    def validate_decimal(cls, value):
        if isinstance(value, (float, bool)):
            raise ValueError("Use decimal strings or integers")  # noqa: TRY004 - Pydantic validation
        return value


class InvoiceExtractionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    vendor_name: str | None = Field(None, max_length=255)
    tax_id: str | None = Field(None, max_length=100)

    invoice_number: str | None = Field(None, max_length=255)
    invoice_date: date | None = None
    due_date: date | None = None

    currency: str | None = Field(None, pattern=r"^[A-Za-z]{3}$")

    subtotal: Decimal | None = Field(None, max_digits=18, decimal_places=4)
    tax: Decimal | None = Field(None, max_digits=18, decimal_places=4)
    total: Decimal | None = Field(None, max_digits=18, decimal_places=4)

    items: list[InvoiceItemSchema] = Field(default_factory=list)

    @field_validator("invoice_date", "due_date", mode="before")
    @classmethod
    def validate_date(cls, value):
        if value is None or isinstance(value, date):
            return value
        if not isinstance(value, str) or len(value) != 10:
            raise ValueError("Expected ISO calendar date")
        return date.fromisoformat(value)

    @field_validator(
        "subtotal",
        "tax",
        "total",
        mode="before",
    )
    @classmethod
    def validate_decimal(cls, value):
        if isinstance(value, (float, bool)):
            raise ValueError("Use decimal strings or integers")  # noqa: TRY004 - Pydantic validation
        return value


class ValidationResultSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule: str
    severity: Literal["info", "warning", "error"] | None = None
    status: CheckStatus
    message: str


class ApprovalPolicySchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    currency: str
    max_auto_total: Decimal | None = Field(ge=0)
    tax_rate: Decimal | None = Field(ge=0, le=1)
    as_of: date

    quantum: Decimal = Field(
        default=Decimal("0.01"),
        gt=0,
    )

    @field_validator("quantum")
    @classmethod
    def validate_quantum(cls, value):
        normalized = value.normalize()

        if normalized.as_tuple().digits != (1,) or normalized > 1:
            raise ValueError("Quantum must be a power of ten <= 1")

        return normalized


class InvoiceItemData(InvoiceItemSchema):
    description: str = Field(min_length=1)
    quantity: Decimal = Field(max_digits=18, decimal_places=4)
    unit_price: Decimal = Field(max_digits=18, decimal_places=4)
    amount: Decimal = Field(max_digits=18, decimal_places=4)


class InvoiceExtraction(InvoiceExtractionSchema):
    """A merged document ready for normalization and line-item persistence."""

    items: list[InvoiceItemData] = Field(default_factory=list)


class VendorSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    vendor_id: str | None = Field(max_length=36)
    confidence: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)
    reason: str = Field(min_length=1, max_length=500)
