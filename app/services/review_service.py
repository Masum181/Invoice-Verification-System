"""Save one authenticated decision per invoice version before resuming its checkpoint."""

import asyncio

from fastapi import HTTPException
from langgraph.types import Command
from psycopg import Error as CheckpointError
from psycopg_pool import PoolTimeout
from pydantic import ValidationError
from sqlalchemy import func, select

from app.agents.common import can_review, missing_invoice_fields
from app.core.config import settings
from app.models import Invoice, OutboxEvent, Review
from app.schemas.agent import InvoiceExtraction
from app.schemas.review import PendingReview, ReviewReceipt, ReviewSubmission
from app.services.verification_service import workflow_config


async def _invoice(db, user, invoice_id, *, lock=False):
    invoice = await db.get(
        Invoice, invoice_id, with_for_update=lock, populate_existing=True
    )
    if invoice is None or not can_review(user, invoice):
        raise HTTPException(404, "Invoice not found")
    return invoice


async def _snapshot(graph, invoice):
    try:
        snapshot = await graph.aget_state(workflow_config(invoice.workflow_thread_id))
    except (CheckpointError, PoolTimeout, TimeoutError, ConnectionError) as exc:
        raise HTTPException(503, "Review checkpoint unavailable") from exc
    if snapshot.values.get("invoice_id") != str(invoice.id):
        raise HTTPException(409, "Missing or mismatched invoice checkpoint")
    return snapshot


def _pending(invoice, snapshot):
    state = snapshot.values
    if (
        invoice.status != "needs_review"
        or snapshot.next != ("human_review",)
        or len(snapshot.interrupts) != 1
        or state.get("version") != invoice.version
        or not state.get("review_cycle")
    ):
        raise HTTPException(409, "Invoice is not awaiting this review")
    return PendingReview(
        invoice_id=invoice.id,
        version=invoice.version,
        review_cycle=state["review_cycle"],
        explanation=state.get("explanation"),
        extracted_data=state.get("normalized_data") or state.get("raw_extraction"),
        validation_results=state.get("validation_results", []),
    )


async def pending_review(db, user, invoice_id, graph):
    invoice = await _invoice(db, user, invoice_id)
    return _pending(invoice, await _snapshot(graph, invoice))


def _validate_changes(original, changes):
    try:
        merged = InvoiceExtraction.model_validate({**(original or {}), **changes})
    except ValidationError as exc:
        raise HTTPException(422, "Invalid corrected invoice") from exc
    missing = missing_invoice_fields(merged)
    if missing:
        raise HTTPException(422, "Missing invoice fields: " + ", ".join(missing))


async def _record(db, user, invoice, payload, graph):
    changes = (
        payload.corrections.model_dump(mode="json", exclude_unset=True)
        if payload.corrections
        else None
    )
    # The invoice lock serializes first submissions across all API workers.
    prior = (
        await db.scalars(
            select(Review)
            .where(
                Review.invoice_id == invoice.id,
                Review.invoice_version == payload.version,
            )
            .limit(2)
        )
    ).all()
    if prior:
        review = prior[0]
        if (
            len(prior) != 1
            or review.reviewer_id != user.id
            or review.action != payload.action
            or review.corrections != changes
            or review.reason != payload.reason
        ):
            raise HTTPException(
                409, "A different decision already exists for this version"
            )
        cycle = await db.scalar(
            select(OutboxEvent.id).where(
                OutboxEvent.aggregate_id == invoice.id,
                OutboxEvent.idempotency_key == "invoice-review:" + payload.review_cycle,
                OutboxEvent.payload["version"].as_integer() == payload.version,
            )
        )
        if not cycle:
            raise HTTPException(409, "Review cycle mismatch")
        return review
    if invoice.status != "needs_review" or invoice.version != payload.version:
        raise HTTPException(409, "Stale invoice version or status")
    snapshot = await _snapshot(graph, invoice)
    pending = _pending(invoice, snapshot)
    if payload.review_cycle != pending.review_cycle:
        raise HTTPException(409, "Review cycle mismatch")
    if changes:
        _validate_changes(snapshot.values.get("raw_extraction"), changes)
    review = Review(
        invoice_id=invoice.id,
        invoice_version=invoice.version,
        reviewer_id=user.id,
        action=payload.action,
        reason=payload.reason,
        original_data=pending.extracted_data,
        corrections=changes,
    )
    db.add(review)
    await db.flush()
    return review


async def _resume(graph, context, invoice, review, cycle):
    snapshot = await _snapshot(graph, invoice)
    state = snapshot.values
    config = workflow_config(invoice.workflow_thread_id)
    if snapshot.interrupts:
        pending = _pending(invoice, snapshot)
        if pending.version > review.invoice_version:
            return  # An identical retry must never answer the next interruption.
        if pending.version != review.invoice_version or pending.review_cycle != cycle:
            raise HTTPException(409, "Stale review checkpoint")
        command = Command(resume={"review_id": str(review.id)})
    elif not snapshot.next and invoice.status in {"approved", "rejected", "failed"}:
        return
    elif snapshot.next and state.get("review_id") == str(review.id):
        # The command was consumed before the worker stopped. Continue the next node.
        command = None
    else:
        raise HTTPException(409, "Checkpoint does not match this decision")
    try:
        await graph.ainvoke(command, config=config, context=context, durability="sync")
    except PermissionError as exc:
        raise HTTPException(403, "Reviewer no longer authorized") from exc
    except (CheckpointError, PoolTimeout, TimeoutError, ConnectionError) as exc:
        raise HTTPException(
            503, "Decision saved. Retry the identical request to resume."
        ) from exc


async def submit_review(
    db, user, invoice_id, payload: ReviewSubmission, graph, context
):
    invoice = await _invoice(db, user, invoice_id, lock=True)
    review = await _record(db, user, invoice, payload, graph)
    await db.commit()
    # A transaction-scoped lock releases on failure or disconnect. Graph nodes
    # use independent sessions, so no invoice row lock is held across execution.
    async with db.begin():
        key = int.from_bytes(invoice_id.bytes[:8], "big", signed=True)
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(key))):
            raise HTTPException(409, "Review in progress. Retry the identical request.")
        await db.refresh(invoice)
        try:
            async with asyncio.timeout(settings.workflow_timeout_seconds):
                await _resume(graph, context, invoice, review, payload.review_cycle)
        except TimeoutError as exc:
            raise HTTPException(
                504, "Review timed out. Retry the identical request."
            ) from exc
        await db.refresh(invoice)
        return ReviewReceipt(
            invoice_id=invoice.id,
            review_id=review.id,
            version=invoice.version,
            status=invoice.status,
        )
