"""Exercise a migrated database, real application startup and a restart during review."""

import asyncio
import base64
import json
import os
from decimal import Decimal
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from alembic.config import Config
from langgraph.checkpoint.postgres import PostgresSaver
from PIL import Image, ImageDraw
from psycopg.conninfo import make_conninfo
from sqlalchemy import inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from alembic import command
from app import main
from app.core.config import settings
from app.db import base
from app.models import OutboxEvent, Vendor


def migrations(connection, operation):
    config = Config()
    config.set_main_option("script_location", "alembic")
    config.attributes["connection"] = connection
    if operation == "upgrade":
        command.upgrade(config, "head")
    else:
        command.check(config)
        enums = {e["name"]: e["labels"] for e in inspect(connection).get_enums()}
        for table in base.Base.metadata.tables.values():
            for column in table.columns:
                if hasattr(column.type, "enums"):
                    assert enums[column.type.name] == column.type.enums


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="Dedicated PostgreSQL required"
)
def test_migrated_workflow(monkeypatch, objects):
    asyncio.run(run(monkeypatch, objects))


async def run(monkeypatch, objects):
    schema = "acceptance_" + uuid4().hex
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
    try:
        # Initial connection predates schema creation. Reconnect for correct reflection.
        await engine.dispose()
        async with engine.begin() as conn:
            await conn.run_sync(migrations, "upgrade")
        with PostgresSaver.from_conn_string(dsn) as saver:
            saver.setup()
        async with engine.begin() as conn:
            await conn.run_sync(migrations, "check")
        monkeypatch.setattr(main, "engine", engine)
        monkeypatch.setattr(main, "AsyncSessionLocal", sessions)
        monkeypatch.setattr(base, "AsyncSessionLocal", sessions)
        monkeypatch.setattr(main, "checkpoint_conninfo", lambda: dsn)
        vendor = Vendor(name="Stationery", tax_id="123", country_code="BD")
        async with sessions.begin() as db:
            db.add(vendor)
        monkeypatch.setattr(settings, "vendor_tax_rates", {str(vendor.id): Decimal(0)})
        monkeypatch.setattr(settings, "currency_decimals", {"BDT": 2})
        monkeypatch.setattr(settings, "auto_approval_limits", {"BDT": Decimal(20)})
        monkeypatch.setattr(settings, "blur_threshold", 0)
        await workflow(monkeypatch, objects)
        async with sessions() as db:
            events = await db.scalars(select(OutboxEvent.event_type))
            assert sorted(events) == ["invoice.approved", "invoice.review_required"]
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


async def workflow(monkeypatch, objects):
    photo = Image.new("RGB", (1050, 1080), "white")
    ImageDraw.Draw(photo).multiline_text(
        (25, 25),
        "Stationery    Tax ID 123     Invoice A0042    2025-01-01\nPen   3 x 5.00   BDT 15.00\nSubtotal 15.00   Tax 0.00   Total 15.00",
        fill="black",
    )
    buf = BytesIO()
    photo.save(buf, "PNG")
    calls = []

    async def vision(transport, request):
        assert request.url.host == "api.cloudflare.com"
        assert request.url.path.endswith("/@cf/meta/llama-3.2-11b-vision-instruct")
        encoded = json.loads(request.content)["image"].split(",", 1)[1]
        calls.append(base64.b64decode(encoded))
        data = {
            "vendor_name": "Stationery",
            "tax_id": "123",
            "invoice_number": "A0042",
            "invoice_date": "2025-01-01",
            "currency": "BDT",
            "subtotal": "15.00",
            "tax": "0",
            "total": "14.00",
            "items": [
                {"description": "Pen", "quantity": 3, "unit_price": "5", "amount": "15"}
            ],
        }
        return httpx.Response(
            200, json={"success": True, "result": {"response": json.dumps(data)}}
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", vision)
    app = main.app
    login = {"email": "acceptance@example.com", "password": "test-only-passphrase"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test/api/v1/"
    ) as client:
        async with app.router.lifespan_context(app):
            registration = await client.post(
                "users/register", json={**login, "full_name": "Test Officer"}
            )
            assert registration.status_code == 201
            token = await client.post(
                "auth/login",
                data={"username": login["email"], "password": login["password"]},
            )
            assert token.status_code == 200
            client.headers["Authorization"] = "Bearer " + token.json()["access_token"]
            upload = await client.post(
                "invoices", files={"file": ("test.png", buf.getvalue(), "image/png")}
            )
            assert upload.status_code == 201, upload.text
            assert upload.json()["status"] == "needs_review"
            assert any(
                c["rule"] == "total" and c["status"] == "failed"
                for c in upload.json()["validation_results"]
            )
            path = str(upload.url.join(upload.headers["location"]))
        assert app.state.invoice_graph is None
        async with app.router.lifespan_context(app):
            pending = await client.get(path + "/review")
            assert pending.status_code == 200, pending.text
            review = pending.json()
            result = await client.post(
                path + "/review",
                json={
                    "version": review["version"],
                    "review_cycle": review["review_cycle"],
                    "action": "correct",
                    "reason": "Total misread",
                    "corrections": {"total": "15.00"},
                },
            )
            assert result.status_code == 200, result.text
            assert result.json()["status"] == "approved"
            detail = (await client.get(path)).json()
            assert Decimal(detail["total"]) == 15 and detail["approved_at"]
            assert detail["validation_results"] and all(
                c["status"] == "passed" for c in detail["validation_results"]
            )
    assert len(calls) == 1
    assert {mime: content for content, mime, _ in objects.values()} == {
        "image/png": buf.getvalue(),
        "image/jpeg": calls[0],
    }
