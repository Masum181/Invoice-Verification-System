from sqlalchemy import func, select
from sqlalchemy.orm import load_only, selectinload

from app.models import InvoiceStatus, UserRole, ValidationResult
from app.models.document import Document
from app.models.invoice import Invoice
from app.repositories.base_repo import add_data


async def add_document_data(db, data):
    return await add_data(db, Document, data)


async def add_invoice_data(db, data):
    return await add_data(db, Invoice, data)


async def invoice_hash_exists(db, checksum: str) -> bool:
    return (
        await db.scalar(select(Invoice.id).where(Invoice.file_hash == checksum))
        is not None
    )


def _visible(user):
    if user.role == UserRole.MANAGER:
        return select(Invoice)
    return select(Invoice).where(Invoice.uploaded_by == user.id)


async def invoice_page(db, user, status, page, per_page):
    query = _visible(user)
    if status is not None:
        query = query.where(Invoice.status == status)
    total = await db.scalar(
        select(func.count()).select_from(query.with_only_columns(Invoice.id).subquery())
    )
    rows = await db.scalars(
        query.options(
            load_only(
                Invoice.id,
                Invoice.version,
                Invoice.status,
                Invoice.original_filename,
                Invoice.invoice_number,
                Invoice.invoice_date,
                Invoice.currency,
                Invoice.total,
                Invoice.created_at,
            )
        )
        .order_by(Invoice.created_at.desc(), Invoice.id.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
    )
    return total, rows.all()


async def invoice_and_checks(db, user, invoice_id):
    # The upload session may have cached the original row before the graph ran.
    invoice = await db.scalar(
        _visible(user)
        .where(Invoice.id == invoice_id)
        .options(selectinload(Invoice.items))
        .execution_options(populate_existing=True)
    )
    if invoice is None:
        return None, []
    # Finalization and review each increment the version after checks are recorded.
    version = invoice.version - {
        InvoiceStatus.APPROVED: 1,
        InvoiceStatus.NEEDS_REVIEW: 1,
        InvoiceStatus.REJECTED: 2,
    }.get(invoice.status, 0)
    checks = await db.scalars(
        select(ValidationResult)
        .where(
            ValidationResult.invoice_id == invoice.id,
            ValidationResult.invoice_version == version,
        )
        .order_by(ValidationResult.rule)
    )
    return invoice, checks.all()


async def processing_metrics(db):
    result = await db.execute(
        select(
            Invoice.status,
            func.count(),
            func.sum(Invoice.processing_time_ms),
            func.count(Invoice.processing_time_ms),
        ).group_by(Invoice.status)
    )
    counts = dict.fromkeys(InvoiceStatus, 0)
    elapsed = samples = 0
    for status, count, duration, measured in result:
        counts[status] = count
        elapsed += duration or 0
        samples += measured
    return counts, elapsed / samples if samples else None
