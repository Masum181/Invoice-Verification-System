from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation, localcontext

from pydantic import ValidationError

from app.schemas.agent import (
    JSON,
    ApprovalPolicySchema,
    CheckStatus,
    InvoiceExtraction,
    InvoiceExtractionSchema,
    ValidationResultSchema,
)


def make_check(
    rule: str,
    status: CheckStatus,
    message: str,
) -> JSON:

    return ValidationResultSchema(
        rule=rule,
        status=status,
        severity={"passed": "info", "failed": "error", "inconclusive": "warning"}[
            status
        ],
        message=message,
    ).model_dump(mode="json")


def normalize_invoice(raw: JSON) -> InvoiceExtraction:
    """Use one strict typed representation for extraction and authorized corrections."""
    invoice = InvoiceExtraction.model_validate(raw)
    if invoice.currency:
        invoice.currency = invoice.currency.upper()
    if not invoice.tax_id:
        invoice.tax_id = None
    return invoice


def financial_policy(state, settings) -> ApprovalPolicySchema:
    currency = state["normalized_data"].get("currency") or ""
    vendor = state.get("vendor_match", {})
    rate = (
        settings.vendor_tax_rates.get(vendor.get("vendor_id"))
        if vendor.get("verified") is True
        else None
    )
    return ApprovalPolicySchema(
        version="1",
        currency=currency,
        as_of=datetime.now(UTC).date(),
        quantum=Decimal(1).scaleb(-settings.currency_decimals.get(currency, 2)),
        max_auto_total=settings.auto_approval_limits.get(currency),
        tax_rate=rate,
    )


def create_check(rule: str, passed: bool | None, message: str) -> JSON:
    status = "inconclusive" if passed is None else "passed" if passed else "failed"
    return make_check(rule, status, message)


def validate_business_rules(raw: JSON, policy: ApprovalPolicySchema) -> list[JSON]:
    with localcontext() as ctx:
        ctx.prec = 48
        return _calculate(raw, policy)


def _calculate(
    raw: JSON,
    policy: ApprovalPolicySchema,
) -> list[JSON]:

    invoice = InvoiceExtractionSchema.model_validate(raw)

    results = []

    def add(rule, condition, message):
        results.append(create_check(rule, condition, message))

    def money(value: Decimal) -> Decimal:

        return value.quantize(
            policy.quantum,
            rounding=ROUND_HALF_UP,
        )

    # Required fields
    required_fields = (
        invoice.vendor_name,
        invoice.invoice_number,
        invoice.invoice_date,
        invoice.currency,
        invoice.subtotal,
        invoice.tax,
        invoice.total,
    )

    add(
        "required_fields",
        all(value is not None and value != "" for value in required_fields)
        and bool(invoice.items),
        "Required invoice information",
    )

    # Date validation
    add(
        "dates",
        None
        if invoice.invoice_date is None
        else (
            invoice.invoice_date <= policy.as_of
            and (invoice.due_date is None or invoice.due_date >= invoice.invoice_date)
        ),
        "Invoice date and due date consistency",
    )

    # Currency validation
    add(
        "currency",
        invoice.currency == policy.currency,
        "Supported currency",
    )

    try:
        # Line-item validation
        items_valid = bool(invoice.items) and all(
            bool(item.description and item.description.strip())
            and item.quantity is not None
            and item.unit_price is not None
            and item.amount is not None
            and item.quantity > 0
            and item.unit_price >= 0
            and item.amount >= 0
            and money(item.quantity * item.unit_price) == item.amount
            for item in invoice.items
        )

        add(
            "line_items",
            items_valid,
            "Quantity multiplied by unit price",
        )

        # Monetary precision
        amounts = (
            invoice.subtotal,
            invoice.tax,
            invoice.total,
        )

        add(
            "nonnegative_amounts",
            all(
                value is not None and value >= 0 and money(value) == value
                for value in amounts
            ),
            "Supported monetary amounts and precision",
        )

        # Subtotal validation
        calculated_subtotal = sum(
            (item.amount for item in invoice.items if item.amount is not None),
            Decimal(0),
        )

        add(
            "subtotal",
            None
            if invoice.subtotal is None or not items_valid
            else calculated_subtotal == invoice.subtotal,
            "Sum of line-item amounts equals subtotal",
        )

        # Tax validation
        add(
            "tax",
            None
            if invoice.subtotal is None
            or invoice.tax is None
            or policy.tax_rate is None
            else money(invoice.subtotal * policy.tax_rate) == invoice.tax,
            "Tax matches the trusted tax policy",
        )

        # Total validation
        add(
            "total",
            None
            if any(value is None for value in amounts)
            else (invoice.subtotal + invoice.tax == invoice.total),
            "Subtotal plus tax equals total",
        )

        # Approval threshold
        add(
            "approval_limit",
            None
            if invoice.total is None or policy.max_auto_total is None
            else (Decimal(0) <= invoice.total <= policy.max_auto_total),
            "Invoice amount is within the approval limit",
        )

    except (InvalidOperation, OverflowError):
        results.append(
            make_check(
                "financial_precision",
                "failed",
                "Unsupported financial precision",
            )
        )

    return results


MANDATORY_RULES = frozenset(
    {
        "document_quality",
        "schema",
        "vendor_identity",
        "duplicates",
        "policy",
        "required_fields",
        "dates",
        "currency",
        "line_items",
        "nonnegative_amounts",
        "subtotal",
        "tax",
        "total",
        "approval_limit",
    }
)


def can_approve(results: list[JSON], *, manager_override: bool = False) -> bool:
    if not isinstance(results, list):
        return False
    try:
        checks = [ValidationResultSchema.model_validate(result) for result in results]
    except ValidationError:
        return False
    rules = {check.rule for check in checks}
    if len(rules) != len(checks) or not MANDATORY_RULES.issubset(rules):
        return False
    return all(
        check.status == "passed"
        or (
            manager_override is True
            and check.rule == "approval_limit"
            and check.status == "failed"
        )
        for check in checks
    )


def can_review(user, invoice) -> bool:
    return bool(
        user
        and user.is_active
        and (
            user.role == "manager"
            or (user.role == "accounts_officer" and invoice.uploaded_by == user.id)
        )
    )


def missing_invoice_fields(invoice: InvoiceExtraction) -> list[str]:
    required = (
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "currency",
        "subtotal",
        "tax",
        "total",
        "items",
    )
    return [name for name in required if getattr(invoice, name) in (None, "", [])]
