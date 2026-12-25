from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import InvoiceStatus, ReviewAction
from app.schemas.agent import InvoiceExtraction


class ReviewSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: int = Field(strict=True, gt=0, le=2147483647)
    review_cycle: str = Field(min_length=1, max_length=100)
    action: ReviewAction
    reason: str | None = Field(default=None, min_length=1, max_length=2000)
    corrections: InvoiceExtraction | None = None

    @model_validator(mode="after")
    def check_action(self):
        if self.action == ReviewAction.CORRECT:
            if not self.corrections or not self.corrections.model_fields_set:
                raise ValueError("A correction requires changed invoice fields")
        elif self.corrections is not None:
            raise ValueError("Only a correction may include invoice fields")
        return self


class ReviewReceipt(BaseModel):
    invoice_id: UUID
    review_id: UUID
    version: int
    status: InvoiceStatus


class PendingReview(BaseModel):
    invoice_id: UUID
    version: int
    review_cycle: str
    explanation: str | None
    extracted_data: dict | None
    validation_results: list[dict]
