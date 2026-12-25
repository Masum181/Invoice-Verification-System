from datetime import date

import pytest

from app.agents.common import (
    MANDATORY_RULES,
    can_approve,
    create_check,
    validate_business_rules,
)
from app.schemas.agent import ApprovalPolicySchema


def calculate(**changes):
    invoice = {
        "vendor_name": "Vendor",
        "invoice_number": "A001",
        "invoice_date": "2025-01-01",
        "currency": "BDT",
        "subtotal": "10.05",
        "tax": "1.01",
        "total": "11.06",
        "items": [
            {
                "description": "Pens",
                "quantity": "2",
                "unit_price": "5.0225",
                "amount": "10.05",
            }
        ],
    }
    policy = ApprovalPolicySchema(
        version="1",
        currency="BDT",
        tax_rate=changes.pop("rate", "0.10"),
        as_of=date(2025, 1, 1),
        max_auto_total=changes.pop("limit", "11.06"),
    )
    results = validate_business_rules({**invoice, **changes}, policy)
    return {r["rule"]: r["status"] for r in results}


def test_half_up_line_and_tax_at_exact_limit():
    assert set(calculate().values()) == {"passed"}


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"invoice_date": "2025-01-02"}, "dates"),
        ({"due_date": "2024-12-31"}, "dates"),
        ({"tax": "1.00", "total": "11.05"}, "tax"),
        ({"total": "11.061"}, "nonnegative_amounts"),
        ({"tax": "-1", "total": "9.05"}, "nonnegative_amounts"),
        ({"total": "11.05"}, "total"),
        ({"subtotal": "9.99"}, "subtotal"),
        ({"items": []}, "line_items"),
        ({"invoice_number": "   "}, "required_fields"),
        ({"currency": "USD"}, "currency"),
        ({"limit": "11.05"}, "approval_limit"),
    ],
)
def test_invalid_financial_data(changes, rule):
    assert calculate(**changes)[rule] == "failed"


def test_no_implicit_tax_or_limit():
    results = calculate(rate=None, limit=None)
    assert results["tax"] == results["approval_limit"] == "inconclusive"


@pytest.mark.parametrize("rule", sorted(MANDATORY_RULES))
def test_every_mandatory_rule_blocks_if_missing_or_inconclusive(rule):
    others = [create_check(r, True, r) for r in MANDATORY_RULES if r != rule]
    passed = create_check(rule, True, rule)
    assert can_approve([*others, passed])
    assert not can_approve(others, manager_override=True)
    assert not can_approve([*others, passed, passed], manager_override=True)
    assert not can_approve(
        [*others, create_check(rule, None, rule)], manager_override=True
    )
    failed = [*others, create_check(rule, False, rule)]
    assert not can_approve(failed)
    assert can_approve(failed, manager_override=True) == (rule == "approval_limit")
