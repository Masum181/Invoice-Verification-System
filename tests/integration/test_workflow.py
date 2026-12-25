"""Real durable graph tests with an isolated PostgreSQL schema and synthetic inputs."""

import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, UploadFile
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from PIL import Image
from psycopg.conninfo import make_conninfo
from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema
from starlette.datastructures import Headers

from app.agents import nodes
from app.agents.checkpoints import open_checkpointer
from app.agents.context import ExtractModels, InvoiceContext, InvoiceSettings
from app.agents.graph import build_invoice_graph
from app.agents.nodes import apply_review_decision_node, prepare_human_review_node
from app.api.v1.router import api_router
from app.core.access_token import issue_tokens
from app.core.exception_handlers import register_exception_handlers
from app.db.base import Base, get_db
from app.middleware.request_size import RequestSizeMiddleware
from app.models import (
    Invoice,
    InvoiceItem,
    OutboxEvent,
    Review,
    User,
    UserSession,
    ValidationResult,
    Vendor,
)
from app.services.verification_service import (
    continue_invoice,
    extraction,
    workflow_config,
)

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="Dedicated PostgreSQL required"
)


@pytest.mark.parametrize(
    "selector", [False, True] if sys.platform == "win32" else [False]
)
@pytest.mark.parametrize(
    "action",
    [
        "approve",
        "reject",
        "late_duplicate",
        "missing_evidence",
        "automatic",
        "review_api",
        "invoice_api",
    ],
)
def test_workflow_restart(selector, action):
    with asyncio.Runner(
        loop_factory=asyncio.SelectorEventLoop if selector else None
    ) as runner:
        runner.run(run_workflow(action))


async def run_workflow(action):
    schema = "workflow_" + uuid4().hex
    url = make_url(os.environ["TEST_DATABASE_URL"])
    engine = create_async_engine(
        url,
        hide_parameters=True,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dsn = make_conninfo(
        url.set(drivername="postgresql").render_as_string(hide_password=False),
        options=f"-c search_path={schema}",
    )
    async with engine.begin() as conn:
        await conn.execute(CreateSchema(schema))
        await conn.run_sync(Base.metadata.create_all)
    try:
        with PostgresSaver.from_conn_string(dsn) as saver:
            saver.setup()
        await exercise(sessions, dsn, action)
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


async def exercise(sessions, dsn, action):
    async with sessions.begin() as db:
        user = User(
            full_name="Test",
            email="test@example.com",
            password_hash="unused",
            role="manager",
        )
        vendor = Vendor(name="Stationery", tax_id="123", country_code="BD")
        db.add_all([user, vendor])
    raw = {
        "vendor_name": "Stationery",
        "tax_id": "123",
        "invoice_number": "0042",
        "invoice_date": "2026-01-01",
        "currency": "bdt",
        "subtotal": "15.00",
        "tax": "0",
        "total": "15.00",
        "items": [
            {
                "description": "Pen",
                "quantity": "3",
                "unit_price": "5",
                "amount": "15.00",
            }
        ],
    }
    vision = SimpleNamespace(
        model_name="synthetic", ainvoke=AsyncMock(return_value=json.dumps(raw))
    )
    context = InvoiceContext(
        sessions,
        InvoiceSettings(
            "bucket",
            "processed",
            blur_threshold=0,
            min_image_height=10,
            min_image_width=10,
            currency_decimals={"BDT": 2},
            vendor_tax_rates={str(vendor.id): Decimal(0)},
            auto_approval_limits={"BDT": Decimal(15 if action == "automatic" else 10)},
        ),
        ExtractModels(vision, None),
    )
    objects = {}

    def put(file_content, object_name, **kwargs):
        objects[object_name] = file_content

    def read(bucket, key, **kwargs):
        return objects[key]

    original = BytesIO()
    Image.new("RGB", (80, 90), "white").save(original, format="PNG")
    file = UploadFile(
        original, filename="invoice.png", headers=Headers({"content-type": "image/png"})
    )
    async with open_checkpointer(dsn) as saver:
        graph = build_invoice_graph(saver)
        with (
            patch("app.services.verification_service.upload_to_minio", put),
            patch("app.agents.agent_service.read_document", read),
            patch("app.agents.agent_service.upload_to_minio", put),
        ):
            if action == "invoice_api":
                await exercise_invoice_api(
                    sessions, graph, context, user, original.getvalue()
                )
                vision.ainvoke.assert_awaited_once()
                return
            async with sessions() as db:
                state = await extraction(
                    db, user, file, None, vision, graph, context=context
                )
        if action == "automatic":
            assert state["terminal_status"] == "approved"
            assert not state.get("manual_approval_override")
            async with sessions() as db:
                saved = await db.get(Invoice, UUID(state["invoice_id"]))
                assert saved.processing_time_ms >= 0
            return
        assert state["final_status"] == "needs_review" and state["__interrupt__"]
        async with sessions() as db:
            invoice = await db.get(Invoice, UUID(state["invoice_id"]))
            event = await db.scalar(select(OutboxEvent))
            assert invoice.version == state["version"] == event.payload["version"]
            assert event.payload["review_cycle"] == state["review_cycle"]
        config = workflow_config(invoice.workflow_thread_id)
        # Simulate a crash after the outbox commit but before the node checkpoint.
        replay = await prepare_human_review_node(
            {**state, "review_attempts": 0, "version": invoice.version - 1},
            SimpleNamespace(context=context),
        )
        assert replay["review_cycle"] == state["review_cycle"]
    assert saver.conn.closed

    async def decision(action, version, corrections=None):
        async with sessions.begin() as db:
            row = Review(
                invoice_id=invoice.id,
                invoice_version=version,
                action=action,
                reviewer_id=user.id,
                corrections=corrections,
            )
            db.add(row)
        return str(row.id)

    async with open_checkpointer(dsn) as restarted:
        graph = build_invoice_graph(restarted)
        snapshot = await graph.aget_state(config)
        assert snapshot.next == ("human_review",) and snapshot.interrupts
        wrong = SimpleNamespace(
            id=uuid4(), workflow_thread_id=invoice.workflow_thread_id
        )
        with pytest.raises(ValueError, match="another invoice"):
            await continue_invoice(wrong, graph, context)
        restored = await continue_invoice(invoice, graph, context)
        assert restored["review_cycle"] == state["review_cycle"]
        if action == "review_api":
            await exercise_api(sessions, restarted, context, user, invoice)
            vision.ainvoke.assert_awaited_once()
            return
        correction = await decision(
            "correct", restored["version"], {"invoice_number": " 0043 "}
        )
        new = await graph.ainvoke(
            Command(resume={"review_id": correction}),
            config=config,
            context=context,
            durability="sync",
        )
        assert (
            new["review_attempts"] == 2 and new["review_cycle"] != state["review_cycle"]
        )
        assert new["schema_valid"] and new["final_status"] == "needs_review"
        assert new["version"] > invoice.version
        with pytest.raises(ValueError, match="Review does not match"):
            await apply_review_decision_node(
                {**new, "review_id": correction, "review_action": "correct"},
                SimpleNamespace(context=context),
            )
        async with sessions() as db:
            saved = await db.get(Invoice, invoice.id)
            assert saved.invoice_number == "0043" and saved.version == new["version"]
            assert await db.scalar(select(func.count()).select_from(InvoiceItem)) == 1
            assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 2
            duplicate = (
                select(ValidationResult.rule)
                .group_by(ValidationResult.invoice_version, ValidationResult.rule)
                .having(func.count() > 1)
            )
            assert await db.scalar(duplicate) is None
        if action in {"late_duplicate", "missing_evidence"}:
            finish = nodes._finish_invoice

            async def change_before_commit(current, runtime, status):
                async with sessions.begin() as db:
                    if action == "late_duplicate":
                        db.add(
                            Invoice(
                                vendor_id=vendor.id,
                                uploaded_by=user.id,
                                invoice_number=" 0043 ",
                                status="approved",
                                original_filename="other.png",
                                file_path="different",
                                file_hash="a" * 64,
                                file_size=15,
                                mime_type="image/png",
                                workflow_thread_id=str(uuid4()),
                            )
                        )
                    else:
                        row = await db.scalar(
                            select(ValidationResult).where(
                                ValidationResult.invoice_id == invoice.id,
                                ValidationResult.invoice_version == current["version"],
                                ValidationResult.rule == "tax",
                            )
                        )
                        await db.delete(row)
                return await finish(current, runtime, status)

            review_id = await decision("approve", new["version"])
            with patch.object(nodes, "_finish_invoice", change_before_commit):
                blocked = await graph.ainvoke(
                    Command(resume={"review_id": review_id}),
                    config=config,
                    context=context,
                    durability="sync",
                )
            assert (
                blocked["final_status"] == "needs_review" and blocked["__interrupt__"]
            )
            rule = "duplicates" if action == "late_duplicate" else "validation_evidence"
            assert any(
                c["rule"] == rule and c["status"] != "passed"
                for c in blocked["validation_results"]
            )
            async with sessions() as db:
                assert (await db.get(Invoice, invoice.id)).approved_at is None
                evidence = await db.scalar(
                    select(ValidationResult).where(
                        ValidationResult.invoice_id == invoice.id,
                        ValidationResult.invoice_version == blocked["version"] - 1,
                        ValidationResult.rule == rule,
                    )
                )
                assert evidence.status != "passed"
                if action == "late_duplicate":
                    assert evidence.details == blocked["duplicate_results"]
                    assert (
                        evidence.details["candidates"][0]["method"]
                        == "vendor_invoice_number"
                    )
                assert not await db.scalar(
                    select(OutboxEvent).where(
                        OutboxEvent.event_type == "invoice.approved"
                    )
                )
            return
        review_id = await decision(action, new["version"])
        final = await graph.ainvoke(
            Command(resume={"review_id": review_id}),
            config=config,
            context=context,
            durability="sync",
        )
        expected = "approved" if action == "approve" else "rejected"
        assert final["terminal_status"] == expected
        assert bool(final.get("manual_approval_override")) == (action == "approve")
        assert final["reviewer_role"] == "manager"
        assert not (await graph.aget_state(config)).next
        async with sessions() as db:
            saved = await db.get(Invoice, invoice.id)
            assert saved.version == final["version"] and saved.status == expected
            assert (
                saved.processing_time_ms == invoice.processing_time_ms
                and saved.processing_time_ms >= 0
            )
            assert saved.processed_at
            assert bool(saved.approved_at) == (action == "approve")
            assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 3
        assert (await continue_invoice(saved, graph, context))[
            "final_status"
        ] == expected
        vision.ainvoke.assert_awaited_once()


async def api_fixture(sessions, context, user):
    app = FastAPI()
    app.add_middleware(RequestSizeMiddleware)
    app.include_router(api_router, prefix="/api/v1")
    register_exception_handlers(app)
    app.state.invoice_context = context

    async def database():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = database

    async def credentials(user_id):
        sid = uuid4()
        tokens, expire = issue_tokens(user_id, sid, datetime.now(UTC))
        async with sessions.begin() as db:
            db.add(
                UserSession(
                    id=sid, user_id=user_id, refresh_token="unused", expires_at=expire
                )
            )
        return {"Authorization": "Bearer " + tokens.access_token}

    async with sessions.begin() as db:
        other = User(
            full_name="Other",
            email="other@example.com",
            password_hash="unused",
            role="accounts_officer",
        )
        db.add(other)
    auth = await credentials(user.id)
    denied = await credentials(other.id)
    return app, auth, denied


async def exercise_api(sessions, saver, context, user, invoice):
    app, auth, denied = await api_fixture(sessions, context, user)
    path = f"/api/v1/invoices/{invoice.id}/review"

    async def interrupted(state, runtime):
        await apply_review_decision_node(state, runtime)
        raise ConnectionError("simulated worker loss")

    with patch("app.agents.graph.apply_review_decision_node", interrupted):
        app.state.invoice_graph = build_invoice_graph(saver)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=denied)).status_code == 404
        pending = (await client.get(path, headers=auth)).json()
        assert pending["version"] == invoice.version
        body = {
            "version": invoice.version,
            "review_cycle": pending["review_cycle"],
            "action": "correct",
            "reason": "Number misread",
            "corrections": {"invoice_number": "0044"},
        }

        async def post(payload):
            return await client.post(path, headers=auth, json=payload)

        assert (await client.post(path, json=body)).status_code == 401
        assert (await client.post(path, headers=denied, json=body)).status_code == 404
        for invalid in [
            {"reviewer_id": str(user.id)},
            {"action": "approve"},
            {"corrections": {}},
            {"corrections": {"total": 2.5}},
            {"corrections": {"status": "approved"}},
            {"corrections": {"items": []}},
        ]:
            assert (await post(body | invalid)).status_code == 422
        assert (await post(body | {"version": invoice.version + 1})).status_code == 409
        assert (await post(body | {"review_cycle": "wrong"})).status_code == 409
        with patch.object(
            app.state.invoice_graph,
            "ainvoke",
            side_effect=ConnectionError("before dispatch"),
        ):
            assert (await post(body)).status_code == 503
        async with sessions() as db:
            assert (await db.get(Invoice, invoice.id)).status == "needs_review"
            assert await db.scalar(select(func.count()).select_from(Review)) == 1
        assert (await post(body | {"review_cycle": "wrong"})).status_code == 409
        assert (await post(body)).status_code == 503
        async with sessions() as db:
            row = (await db.scalars(select(Review))).one()
            assert (
                row.original_data["invoice_number"] == "0042"
                and row.reviewer_id == user.id
            )
            assert (
                row.reason == body["reason"] and row.corrections == body["corrections"]
            )
            assert (await db.get(Invoice, invoice.id)).status == "processing"
        app.state.invoice_graph = build_invoice_graph(saver)
        result = await post(body)
        assert result.status_code == 200, result.text
        assert result.json()["review_id"] == str(row.id)
        assert result.json()["status"] == "needs_review"
        assert (await post(body)).json() == result.json()
        assert (await post(body | {"reason": "Different decision"})).status_code == 409
        pending = (await client.get(path, headers=auth)).json()
        assert pending["extracted_data"]["invoice_number"] == "0044"
        decision = {
            "version": pending["version"],
            "review_cycle": pending["review_cycle"],
            "action": "approve",
        }
        results = await asyncio.gather(
            post(decision), post(decision | {"action": "reject"})
        )
        assert sorted(r.status_code for r in results) == [200, 409]
        winner = next(r.json() for r in results if r.status_code == 200)
        assert winner["status"] in {"approved", "rejected"}
        action = "approve" if results[0].status_code == 200 else "reject"
        assert (await post(decision | {"action": action})).json() == winner
        assert (await client.get(path, headers=auth)).status_code == 409
        detail = (await client.get(path.removesuffix("/review"), headers=auth)).json()
        assert detail["status"] == winner["status"] and detail["validation_results"]
        assert detail["invoice_number"] == "0044"
        async with sessions() as db:
            assert await db.scalar(select(func.count()).select_from(Review)) == 2
            assert await db.scalar(select(func.count()).select_from(OutboxEvent)) == 3
        async with sessions.begin() as db:
            login = await db.scalar(
                select(UserSession).where(UserSession.user_id == user.id)
            )
            login.is_revoked = True
        assert (await post(decision)).status_code == 401


async def exercise_invoice_api(sessions, graph, context, user, content):
    app, manager, officer = await api_fixture(sessions, context, user)
    app.state.invoice_graph = graph
    path = "/api/v1/invoices"
    metrics = "/api/v1/metrics"
    files = {"file": ("invoice.png", content, "image/png")}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        denied = await client.post(path, files=files)
        assert (
            denied.status_code == 401 and denied.headers["www-authenticate"] == "Bearer"
        )
        assert (await client.get(path)).status_code == 401
        assert (await client.get(metrics, headers=officer)).status_code == 403
        assert (await client.get(metrics, headers=manager)).json()["total"] == 0
        assert (
            await client.post(
                path, headers=officer, files={"file": ("x.png", b"bad", "image/png")}
            )
        ).status_code == 422
        assert (
            await client.post(
                path, headers=officer, files={"file": ("x.txt", content, "text/plain")}
            )
        ).status_code == 415

        created = await client.post(path, headers=officer, files=files)
        assert created.status_code == 201, created.text
        detail = created.json()
        location = created.headers["location"]
        assert location == path + "/" + detail["invoice_id"]
        assert detail["status"] == "needs_review" and detail["version"] > 1
        assert detail["items"][0]["description"] == "Pen"
        assert detail["vendor_name"] == "Stationery" and Decimal(detail["total"]) == 15
        assert any(
            c["rule"] == "approval_limit" and c["status"] == "failed"
            for c in detail["validation_results"]
        )
        for key in (
            "file_hash",
            "file_path",
            "raw_extraction",
            "workflow_thread_id",
            "bucket_name",
            "details",
            "__interrupt__",
        ):
            assert key not in created.text
        assert (await client.get(location, headers=officer)).json() == detail
        assert (await client.get(location, headers=manager)).json() == detail
        assert (
            await client.post(path, headers=officer, files=files)
        ).status_code == 409
        assert (await client.get(location + "/review", headers=officer)).json()[
            "version"
        ] == detail["version"]

        # Exercise a committed upload followed by a temporary worker failure.
        other = BytesIO()
        Image.new("RGB", (80, 90), "blue").save(other, format="PNG")
        with patch.object(graph, "ainvoke", side_effect=TimeoutError("PRIVATE")):
            failed = await client.post(
                path,
                headers=manager,
                files={"file": ("other.png", other.getvalue(), "image/png")},
            )
        assert failed.status_code == 504 and "PRIVATE" not in failed.text
        saved = failed.headers["location"]
        assert (await client.get(saved, headers=manager)).json()["status"] == "uploaded"
        assert (await client.get(saved, headers=officer)).status_code == 404
        own = (await client.get(path, headers=officer)).json()
        assert (
            own["pagination"]["total_items"] == 1
            and own["items"][0]["invoice_id"] == detail["invoice_id"]
        )
        page = (await client.get(path + "?per_page=1", headers=manager)).json()
        assert page["pagination"]["has_next"] and len(page["items"]) == 1
        queue = (
            await client.get(path + "?status=needs_review", headers=manager)
        ).json()
        assert queue["items"] == own["items"]
        for query in ("status=invalid", "page=0", "per_page=101"):
            assert (
                await client.get(path + "?" + query, headers=officer)
            ).status_code == 422
        stats = (await client.get(metrics, headers=manager)).json()
        assert stats["total"] == 2 and stats["by_status"]["needs_review"] == 1
        assert stats["by_status"]["approved"] == 0
        async with sessions() as db:
            first = await db.get(Invoice, UUID(detail["invoice_id"]))
            assert (
                stats["average_processing_time_ms"] == first.processing_time_ms
                and first.processing_time_ms >= 0
            )
