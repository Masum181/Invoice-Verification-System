from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outh2 import require_role
from app.db.base import get_db
from app.models import InvoiceStatus, User
from app.schemas.invoice import InvoiceDetail, InvoiceMetrics, InvoicePage
from app.schemas.review import PendingReview, ReviewReceipt, ReviewSubmission
from app.services import verification_service as invoices
from app.services.review_service import pending_review, submit_review

router = APIRouter(tags=["invoices"])
Reviewer = Annotated[User, Depends(require_role("accounts_officer", "manager"))]
Database = Annotated[AsyncSession, Depends(get_db)]


@router.post("/invoices", status_code=201)
async def upload_invoice(
    request: Request, response: Response, db: Database, user: Reviewer, file: UploadFile
) -> InvoiceDetail:
    """Validate and process one PDF, PNG or JPEG, returning the saved invoice."""
    context = request.app.state.invoice_context
    state = await invoices.extraction(
        db,
        user,
        file,
        context.models.llm_model,
        context.models.vlm_model,
        request.app.state.invoice_graph,
        context=context,
    )
    invoice_id = UUID(state["invoice_id"])
    response.headers["Location"] = request.app.url_path_for(
        "get_invoice", invoice_id=invoice_id
    )
    return await invoices.invoice_detail(db, user, invoice_id)


@router.get("/invoices")
async def list_invoices(
    db: Database,
    user: Reviewer,
    status: InvoiceStatus | None = None,
    page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
) -> InvoicePage:
    """List authorized invoices newest first. Filter by needs_review for the review queue."""
    return await invoices.list_invoices(db, user, status, page, per_page)


@router.get("/metrics")
async def metrics(
    db: Database, user: Annotated[User, Depends(require_role("manager"))]
) -> InvoiceMetrics:
    """Management totals and mean time from creation to first decision, excluding unmeasured invoices."""
    return await invoices.invoice_metrics(db)


@router.get("/invoices/{invoice_id}")
async def get_invoice(invoice_id: UUID, db: Database, user: Reviewer) -> InvoiceDetail:
    """Return invoice fields, ordered line items and verification results."""
    return await invoices.invoice_detail(db, user, invoice_id)


@router.get("/invoices/{invoice_id}/review")
async def get_review(
    invoice_id: UUID, request: Request, db: Database, user: Reviewer
) -> PendingReview:
    """Read the current interruption and its version before submitting a decision."""
    return await pending_review(db, user, invoice_id, request.app.state.invoice_graph)


@router.post("/invoices/{invoice_id}/review")
async def review_invoice(
    invoice_id: UUID,
    payload: ReviewSubmission,
    request: Request,
    db: Database,
    user: Reviewer,
) -> ReviewReceipt:
    """Retry the identical submission after a temporary failure. Corrections replace supplied fields."""
    return await submit_review(
        db,
        user,
        invoice_id,
        payload,
        request.app.state.invoice_graph,
        request.app.state.invoice_context,
    )
