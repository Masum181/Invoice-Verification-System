from langgraph.graph import END, START, StateGraph

from app.agents.context import InvoiceContext
from app.agents.nodes import (
    apply_review_decision_node,
    approve_invoice_node,
    assess_document_quality_node,
    detect_duplicates_node,
    early_review_node,
    evaluate_approval_policy_node,
    extract_invoice_node,
    generate_explanation_node,
    human_review_node,
    initialize_invoice_node,
    match_vendor_node,
    normalize_invoice_node,
    prepare_human_review_node,
    preprocess_document_node,
    reject_invoice_node,
    validate_business_rules_node,
    validate_extraction_schema_node,
)
from app.agents.routing_nodes import (
    route_after_apply,
    route_final_approval,
    route_human_review,
    route_initialization,
    route_policy,
    route_quality,
    route_schema,
)
from app.schemas.agent import InvoiceInput, InvoiceState


def build_invoice_graph(checkpointer):

    builder = StateGraph(
        state_schema=InvoiceState,
        input_schema=InvoiceInput,
        context_schema=InvoiceContext,
    )

    # Register actual implementations

    builder.add_node("initialize", initialize_invoice_node)
    builder.add_node("preprocess", preprocess_document_node)
    builder.add_node("quality", assess_document_quality_node)
    builder.add_node("extract", extract_invoice_node)
    builder.add_node("schema", validate_extraction_schema_node)
    builder.add_node("normalize", normalize_invoice_node)
    builder.add_node("vendor_matching", match_vendor_node)
    builder.add_node("business_validation", validate_business_rules_node)
    builder.add_node("duplicate_detection", detect_duplicates_node)
    builder.add_node("approval_policy", evaluate_approval_policy_node)
    builder.add_node("early_review", early_review_node)
    builder.add_node("explanation", generate_explanation_node)
    builder.add_node("prepare_review", prepare_human_review_node)
    builder.add_node("human_review", human_review_node)
    builder.add_node("apply_review", apply_review_decision_node)
    builder.add_node("approve", approve_invoice_node)
    builder.add_node("reject", reject_invoice_node)

    # Entry

    builder.add_edge(START, "initialize")

    builder.add_conditional_edges(
        "initialize",
        route_initialization,
        {
            "finished": END,
            "continue": "preprocess",
        },
    )

    # Document processing

    builder.add_edge("preprocess", "quality")

    builder.add_conditional_edges(
        "quality",
        route_quality,
        {
            "extract": "extract",
            "review": "early_review",
        },
    )

    # Extraction and schema validation

    builder.add_edge("extract", "schema")

    builder.add_conditional_edges(
        "schema",
        route_schema,
        {
            "valid": "normalize",
            "retry": "extract",
            "review": "early_review",
        },
    )

    # Verification

    builder.add_edge("normalize", "vendor_matching")

    builder.add_edge(
        "vendor_matching",
        "business_validation",
    )

    builder.add_edge(
        "business_validation",
        "duplicate_detection",
    )

    builder.add_edge(
        "duplicate_detection",
        "approval_policy",
    )

    builder.add_conditional_edges(
        "approval_policy",
        route_policy,
        {
            "approve": "approve",
            "review": "explanation",
        },
    )

    # Review preparation

    builder.add_edge("early_review", "explanation")

    builder.add_edge("explanation", "prepare_review")

    builder.add_edge("prepare_review", "human_review")

    # Human intervention

    builder.add_conditional_edges(
        "human_review",
        route_human_review,
        {
            "correct": "apply_review",
            "approve": "apply_review",
            "reject": "reject",
        },
    )

    builder.add_conditional_edges(
        "apply_review",
        route_after_apply,
        {
            "revalidate": "schema",
            "evaluate": "vendor_matching",
            "incomplete": "early_review",
        },
    )

    # Final approval

    builder.add_conditional_edges(
        "approve",
        route_final_approval,
        {
            "finished": END,
            "review": "explanation",
        },
    )

    builder.add_edge("reject", END)

    return builder.compile(
        checkpointer=checkpointer,
    )
