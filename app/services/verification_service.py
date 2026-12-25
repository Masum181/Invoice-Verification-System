import asyncio
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import HTTPException, UploadFile
from langgraph.graph.state import CompiledStateGraph
from psycopg import Error as CheckpointError
from psycopg_pool import PoolTimeout
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.agents.agent_service import InvalidDocument, inspect_document
from app.agents.context import InvoiceContext, build_invoice_context
from app.agents.llm_utils import ProviderFailure
from app.core.config import settings
from app.db.base import AsyncSessionLocal
from app.models import Document, Invoice
from app.providers.object_storage import (
    ObjectMissing,
    StorageError,
    cleanup_object,
    upload_to_minio,
)
from app.repositories.verification_repo import (
    add_document_data,
    add_invoice_data,
    invoice_and_checks,
    invoice_hash_exists,
    invoice_page,
    processing_metrics,
)
from app.schemas.base import PaginationMeta
from app.schemas.invoice import (
    InvoiceDetail,
    InvoiceMetrics,
    InvoicePage,
    InvoiceSummary,
)
from app.utils.logger import logging


async def record_upload(
    db,
    *,
    user_id,
    filename,
    object_name,
    mime_type,
    file_size,
    checksum,
    content: bytes | None = None,
    page_count: int | None = None,
    thread_id: str | None = None,
):
    """Reserve the unique checksum before sending bytes to storage.

    With no content, register an existing object without taking ownership of it.
    """
    bucket = settings.document_s3_bucket
    upload = None
    committing = False
    try:
        document = await add_document_data(
            db,
            {
                "user_id": user_id,
                "original_filename": filename,
                "object_name": object_name,
                "bucket_name": bucket,
                "file_extension": Path(filename).suffix.lower(),
                "mime_type": mime_type,
                "file_size": file_size,
                "checksum_sha256": checksum,
                "metadata_": {"page_count": page_count} if page_count else {},
            },
        )
        invoice = await add_invoice_data(
            db,
            {
                "document_id": document.id,
                "uploaded_by": document.user_id,
                "file_path": document.object_name,
                "file_hash": document.checksum_sha256,
                "file_size": document.file_size,
                "original_filename": document.original_filename,
                "mime_type": document.mime_type,
                "page_count": page_count,
                "workflow_thread_id": thread_id or str(uuid4()),
            },
        )
        if content is not None:
            upload = asyncio.create_task(
                asyncio.to_thread(
                    upload_to_minio,
                    file_content=content,
                    object_name=object_name,
                    content_type=mime_type,
                    bucket_name=bucket,
                )
            )
            await asyncio.shield(upload)
        committing = True
        await db.commit()
        return invoice
    except (Exception, asyncio.CancelledError):
        await db.rollback()
        if upload is not None:
            # A worker thread can finish the PUT even after its request is cancelled.
            await asyncio.gather(upload, return_exceptions=True)
            if committing:
                # A broken connection during COMMIT may hide a successful commit.
                try:
                    async with AsyncSessionLocal() as observer:
                        if (
                            await observer.scalar(
                                select(Document.id).where(
                                    Document.object_name == object_name
                                )
                            )
                            is None
                        ):
                            await asyncio.to_thread(cleanup_object, bucket, object_name)
                except SQLAlchemyError:
                    logging.error(
                        "Cannot confirm commit; retained storage key %s for reconciliation",
                        object_name,
                    )
            else:
                await asyncio.to_thread(cleanup_object, bucket, object_name)
        raise


_EXTENSIONS = {
    "application/pdf": {".pdf"},
    "image/png": {".png"},
    "image/jpeg": {".jpg", ".jpeg"},
}


async def validate_upload(file: UploadFile) -> tuple[bytes, str, int]:
    filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    mime = file.content_type
    if mime not in settings.ALLOWED_TYPE or mime not in _EXTENSIONS:
        raise HTTPException(415, "Unsupported file type")
    if (
        not filename.isprintable()
        or len(filename) > 255
        or Path(filename).suffix.lower() not in _EXTENSIONS[mime]
    ):
        raise HTTPException(422, "Invalid filename or extension for content type")
    if file.size is not None and file.size > settings.MAX_SIZE:
        raise HTTPException(413, "File size exceeds the upload limit")
    await file.seek(0)
    content = await file.read(settings.MAX_SIZE + 1)
    if len(content) > settings.MAX_SIZE:
        raise HTTPException(413, "File size exceeds the upload limit")
    if not content:
        raise HTTPException(422, "Empty document")
    try:
        pages = await asyncio.to_thread(inspect_document, content, mime)
    except InvalidDocument as exc:
        raise HTTPException(422, str(exc)) from exc
    return content, filename, pages


async def store_invoice(db, user_id, file: UploadFile, *, thread_id: str | None = None):
    logging.info("inside store invoice")
    content, filename, page_count = await validate_upload(file)
    logging.info("validated the file")
    checksum = sha256(content).hexdigest()
    if await invoice_hash_exists(db, checksum):
        raise HTTPException(409, "Duplicate invoice file")
    object_name = f"invoices/{uuid4()}/original{Path(filename).suffix.lower()}"
    logging.info(f"object name is created: {object_name}")
    try:
        return await record_upload(
            db,
            user_id=user_id,
            filename=filename,
            object_name=object_name,
            mime_type=file.content_type,
            file_size=len(content),
            checksum=checksum,
            content=content,
            page_count=page_count,
            thread_id=thread_id,
        )
    except IntegrityError as exc:
        # A concurrent submission can win between the lookup and unique-index flush.
        if await invoice_hash_exists(db, checksum):
            raise HTTPException(409, "Duplicate invoice file") from exc
        raise
    except StorageError as exc:
        raise HTTPException(503, "Invoice storage unavailable") from exc


def workflow_config(thread_id: str) -> dict:
    if not thread_id:
        raise ValueError("Missing invoice workflow thread")
    return {"configurable": {"thread_id": thread_id}}


async def continue_invoice(
    invoice: Invoice, graph: CompiledStateGraph, context: InvoiceContext
):
    """Recover an interrupted worker without replaying completed steps or answering a review."""
    config = workflow_config(invoice.workflow_thread_id)
    snapshot = await graph.aget_state(config)
    if snapshot.values and snapshot.values.get("invoice_id") != str(invoice.id):
        raise ValueError("Checkpoint belongs to another invoice")
    if snapshot.interrupts or (snapshot.values and not snapshot.next):
        return snapshot.values
    initial = None if snapshot.next else {"invoice_id": str(invoice.id)}
    async with asyncio.timeout(settings.workflow_timeout_seconds):
        return await graph.ainvoke(
            initial, config=config, context=context, durability="sync"
        )


async def extraction(
    db,
    user,
    file: UploadFile,
    llm_model,
    vlm_model,
    graph: CompiledStateGraph,
    *,
    context: InvoiceContext | None = None,
):
    context = context or build_invoice_context(AsyncSessionLocal, vlm_model, llm_model)
    logging.info("created context")
    thread_id = str(uuid4())
    invoice = None
    stage = "checkpoint state lookup"
    try:
        async with asyncio.timeout(settings.workflow_timeout_seconds):
            config = workflow_config(thread_id)
            logging.info("created config")
            snapshot = await graph.aget_state(config)
            logging.info("created snapshot")
            if snapshot.values or snapshot.next:
                raise HTTPException(409, "Invoice workflow thread already exists")
            logging.info("try to store the invoice")
            stage = "invoice upload and storage"
            invoice = await store_invoice(db, user.id, file, thread_id=thread_id)
            logging.info("invoice created")
            stage = "invoice workflow execution"
            return await graph.ainvoke(
                {"invoice_id": str(invoice.id)},
                config=config,
                context=context,
                durability="sync",
            )
    except (
        CheckpointError,
        PoolTimeout,
        StorageError,
        InvalidDocument,
        TimeoutError,
        ProviderFailure,
        httpx.HTTPError,
        ConnectionError,
    ) as exc:
        logging.error(
            "Invoice processing failed: stage=%s invoice_id=%s exception_type=%s",
            stage,
            str(invoice.id) if invoice is not None else "not-created",
            type(exc).__name__,
        )
        error = _processing_error(exc)
        if invoice is not None:
            # Upload committed before the worker failed. Expose the durable resource
            # so the caller can inspect it without uploading the same bytes again.
            error.headers = {"Location": f"/api/v1/invoices/{invoice.id}"}
        raise error from exc


def _processing_error(exc):
    if isinstance(exc, (CheckpointError, PoolTimeout)):
        return HTTPException(503, "Workflow checkpoint storage unavailable")
    if isinstance(exc, ObjectMissing):
        return HTTPException(404, "Stored document not found")
    if isinstance(exc, StorageError):
        return HTTPException(503, "Invoice storage unavailable")
    if isinstance(exc, InvalidDocument):
        return HTTPException(422, "Stored document could not be processed")
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or (
        isinstance(exc, ProviderFailure) and exc.timeout
    ):
        return HTTPException(504, "Invoice processing timed out.")
    return HTTPException(502, "An invoice provider is unavailable.")


async def list_invoices(db, user, status, page, per_page) -> InvoicePage:
    total, rows = await invoice_page(db, user, status, page, per_page)
    pages = (total + per_page - 1) // per_page
    return InvoicePage(
        items=rows,
        pagination=PaginationMeta(
            page=page,
            per_page=per_page,
            total_items=total,
            total_pages=pages,
            returned_items=len(rows),
            has_next=page < pages,
            has_previous=page > 1,
        ),
    )


async def invoice_detail(db, user, invoice_id) -> InvoiceDetail:
    invoice, checks = await invoice_and_checks(db, user, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Invoice not found")
    data = invoice.extracted_data or {}
    return InvoiceDetail(
        **InvoiceSummary.model_validate(invoice).model_dump(),
        vendor_name=data.get("vendor_name"),
        due_date=invoice.due_date,
        subtotal=invoice.subtotal,
        tax=invoice.tax,
        page_count=invoice.page_count,
        processed_at=invoice.processed_at,
        approved_at=invoice.approved_at,
        items=sorted(invoice.items, key=lambda item: item.line_number),
        validation_results=checks,
    )


async def invoice_metrics(db) -> InvoiceMetrics:
    counts, average = await processing_metrics(db)
    return InvoiceMetrics(
        total=sum(counts.values()), by_status=counts, average_processing_time_ms=average
    )
