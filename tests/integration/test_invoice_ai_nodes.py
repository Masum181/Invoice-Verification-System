"""Phase 4 with real LangGraph, ephemeral PostgreSQL and synthetic inference."""

import asyncio
import json
import os
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.agents.context import ExtractModels, InvoiceContext, InvoiceSettings
from app.agents.nodes import (
    extract_invoice_node,
    match_vendor_node,
    normalize_invoice_node,
    validate_extraction_schema_node,
)
from app.agents.routing_nodes import route_schema
from app.db.base import Base
from app.models import Invoice, InvoiceItem, User, Vendor
from app.providers.llm_providers import vlm_model
from app.schemas.agent import InvoiceState


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="Requires dedicated PostgreSQL test URL"
)
def test_invoice_ai_nodes():
    asyncio.run(run())


async def run():
    schema = "ai_test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"],
        hide_parameters=True,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(CreateSchema(schema))
        await conn.run_sync(Base.metadata.create_all)
    try:
        await exercise(sessions)
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


async def exercise(sessions):
    async with sessions.begin() as db:
        vendor = Vendor(name="Sample Supplies", tax_id="001", country_code="BD")
        user = User(
            full_name="Test", email="synthetic@example.com", password_hash="unused"
        )
        db.add_all([vendor, user])
        await db.flush()
        invoice = Invoice(
            uploaded_by=user.id,
            file_path="key",
            file_hash="a" * 64,
            file_size=42,
            mime_type="application/pdf",
            original_filename="original.pdf",
            workflow_thread_id=str(uuid4()),
            status="processing",
        )
        db.add(invoice)
    graph = StateGraph(InvoiceState, context_schema=InvoiceContext)
    graph.add_node("extract", extract_invoice_node)
    graph.add_node("schema", validate_extraction_schema_node)
    graph.add_node("normalize", normalize_invoice_node)
    graph.add_node("vendor", match_vendor_node)
    graph.add_edge(START, "extract")
    graph.add_edge("extract", "schema")
    graph.add_conditional_edges(
        "schema",
        route_schema,
        {"valid": "normalize", "retry": "extract", "review": END},
    )
    graph.add_edge("normalize", "vendor")
    graph.add_edge("vendor", END)
    workflow = graph.compile()
    outputs = iter(
        [
            {},
            {
                "vendor_name": "Sample Supplies",
                "tax_id": "001",
                "currency": "BDT",
                "invoice_number": "0038",
                "invoice_date": "2026-04-15",
                "subtotal": "10.20",
                "tax": "0",
                "total": "10.20",
                "items": [
                    {
                        "description": "Book",
                        "quantity": "2",
                        "unit_price": "5.10",
                        "amount": "10.20",
                    }
                ],
            },
        ]
    )

    def respond(request):
        return httpx.Response(
            200,
            json={"success": True, "result": {"response": json.dumps(next(outputs))}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        context = InvoiceContext(
            sessions,
            InvoiceSettings("originals", "processed"),
            ExtractModels(vlm_model(client), None),
        )
        with patch(
            "app.agents.nodes.image_to_data_url",
            return_value="data:image/jpeg;base64,AA==",
        ):
            state = await workflow.ainvoke(
                {
                    "invoice_id": str(invoice.id),
                    "version": invoice.version,
                    "processed_pages": ["page"],
                },
                context=context,
            )
        assert state["schema_valid"] and state["extraction_attempts"] == 2
        assert state["vendor_match"]["verified"]
        async with sessions() as db:
            saved = await db.get(Invoice, invoice.id)
            assert saved.vendor_id == vendor.id and saved.version == state["version"]
            assert saved.extraction_model == context.models.vlm_model.model_name
            assert (
                saved.invoice_date == date(2026, 4, 15)
                and saved.invoice_number == "0038"
            )
            assert saved.total == Decimal("10.20")
            assert (await db.scalar(select(InvoiceItem))).unit_price == Decimal("5.10")

        rt = SimpleNamespace(context=context)
        for name, tax in [
            ("Another Vendor", "001"),
            ("Sample Supplies", "unknown"),
            ("Sample Supplies", None),
            ("Sample Supply", None),
        ]:
            state["normalized_data"].update(vendor_name=name, tax_id=tax)
            state.update(await match_vendor_node(state, rt))
            assert not state["vendor_match"]["verified"]
        async with sessions.begin() as db:
            assert (await db.get(Invoice, invoice.id)).vendor_id is None
            db.add(Vendor(name=vendor.name, tax_id="001", country_code="BD"))
        state["normalized_data"].update(vendor_name=vendor.name, tax_id="001")
        ambiguous = await match_vendor_node(state, rt)
        assert not ambiguous["vendor_match"]["verified"]
