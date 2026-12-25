"""Use a dedicated PostgreSQL test URL. Never fall back to the application database."""

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core.config import settings
from app.db.base import Base, get_db
from app.main import app
from app.models import Document, Invoice, User, UserSession
from app.services.verification_service import record_upload


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="Requires dedicated PostgreSQL test URL"
)
def test_phase2():
    asyncio.run(run_phase2())


async def run_phase2():
    schema = "test_" + uuid4().hex
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"],
        hide_parameters=True,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def database():
        async with sessions() as db:
            yield db

    async with engine.begin() as conn:
        await conn.execute(CreateSchema(schema))
        await conn.run_sync(Base.metadata.create_all)
    app.dependency_overrides[get_db] = database
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://test/api/v1/"
        ) as client:
            await exercise(client, sessions)
    finally:
        app.dependency_overrides.pop(get_db)
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


async def exercise(client, sessions):
    registration = {
        "full_name": " Test User ",
        "email": "Test@example.com",
        "password": "synthetic password",
    }
    bad = await client.post("users/register", json={**registration, "role": "manager"})
    assert bad.status_code == 422 and registration["password"] not in bad.text
    result = await client.post("users/register", json=registration)
    assert result.status_code == 201
    data = result.json()["data"]
    assert data["full_name"] == "Test User" and data["role"] == "accounts_officer"
    assert "password" not in result.text
    assert (await client.post("users/register", json=registration)).status_code == 409
    credentials = {
        "username": registration["email"],
        "password": registration["password"],
    }
    assert (
        await client.post("auth/login", data={**credentials, "password": "invalid"})
    ).status_code == 401
    first = (await client.post("auth/login", data=credentials)).json()
    second = (await client.post("auth/login", data=credentials)).json()
    async with sessions() as db:
        user = await db.scalar(select(User))
        user_id = user.id
        assert user.password_hash != registration["password"]
        digests = (await db.scalars(select(UserSession.refresh_token))).all()
        assert len(digests) == 2 and all(len(d) == 64 for d in digests)

    def auth(token):
        return {"Authorization": "Bearer " + token}

    assert (
        await client.post("auth/logout-all", headers=auth(first["refresh_token"]))
    ).status_code == 401
    assert (
        await client.post("auth/refresh", json={"refresh_token": first["access_token"]})
    ).status_code == 401
    assert (
        await client.post("auth/refresh", json={"refresh_token": "bad"})
    ).status_code == 401
    rotated = await client.post("auth/refresh")
    assert rotated.status_code == 200
    assert (
        await client.post(
            "auth/refresh", json={"refresh_token": second["refresh_token"]}
        )
    ).status_code == 401

    async def refresh_once():
        return await client.post(
            "auth/refresh", json={"refresh_token": first["refresh_token"]}
        )

    responses = await asyncio.gather(refresh_once(), refresh_once())
    assert sorted(r.status_code for r in responses) == [200, 401]
    fresh = next(r.json() for r in responses if r.status_code == 200)
    assert (
        await client.post("auth/logout", json={"refresh_token": fresh["refresh_token"]})
    ).status_code == 200
    assert (
        await client.post("auth/logout-all", headers=auth(fresh["access_token"]))
    ).status_code == 401
    assert (
        await client.post(
            "auth/logout-all", headers=auth(rotated.json()["access_token"])
        )
    ).status_code == 200
    assert (
        await client.post(
            "auth/refresh", json={"refresh_token": rotated.json()["refresh_token"]}
        )
    ).status_code == 401
    active = (await client.post("auth/login", data=credentials)).json()
    async with sessions.begin() as db:
        await db.execute(update(User).where(User.id == user_id).values(is_active=False))
    assert (await client.post("auth/login", data=credentials)).status_code == 401
    assert (
        await client.post("auth/logout-all", headers=auth(active["access_token"]))
    ).status_code == 401
    assert (
        await client.post(
            "auth/refresh", json={"refresh_token": active["refresh_token"]}
        )
    ).status_code == 401
    args = {
        "user_id": user_id,
        "filename": "test.pdf",
        "mime_type": "application/pdf",
        "file_size": 10,
        "checksum": "a" * 64,
    }
    async with sessions() as db:
        invoice = await record_upload(db, object_name="first.pdf", **args)
        async with sessions() as reader:
            saved = await reader.get(Invoice, invoice.id)
            original = await reader.get(Document, saved.document_id)
            assert (
                original.object_name == saved.file_path
                and original.user_id == saved.uploaded_by
            )
        with pytest.raises(IntegrityError):
            await record_upload(db, object_name="second.pdf", **args)
        assert await db.scalar(select(func.count()).select_from(Document)) == 1

    # Observe the actual intake commit through a second session at graph handoff.
    from io import BytesIO
    from unittest.mock import patch

    from fastapi import UploadFile
    from starlette.datastructures import Headers

    from app.services.verification_service import extraction

    class FakeGraph:
        async def aget_state(self, config):
            from types import SimpleNamespace

            return SimpleNamespace(values={}, next=())

        async def ainvoke(self, state, *, config, context, durability):
            assert durability == "sync"
            from uuid import UUID

            async with sessions() as observer:
                saved = await observer.get(Invoice, UUID(state["invoice_id"]))
                assert saved.workflow_thread_id == config["configurable"]["thread_id"]
                assert saved.document_id is not None
                assert context.session_factory is sessions
                from types import SimpleNamespace

                from app.agents.nodes import initialize_invoice_node

                initialized = await initialize_invoice_node(
                    state, SimpleNamespace(context=context)
                )
                assert initialized["bucket_name"] == settings.document_s3_bucket
                assert initialized["file_path"] == saved.file_path
                assert initialized["file_hash"] == saved.file_hash
                assert initialized["version"] == saved.version + 1
                assert saved.page_count == 1
                return saved.file_path

    import pymupdf

    with pymupdf.open() as pdf:
        pdf.new_page(width=72, height=72)
        content = pdf.tobytes()
    upload = UploadFile(
        BytesIO(content),
        size=len(content),
        filename="a.pdf",
        headers=Headers({"content-type": "application/pdf"}),
    )
    with (
        patch("app.services.verification_service.upload_to_minio") as put,
        patch("app.services.verification_service.AsyncSessionLocal", sessions),
    ):
        async with sessions() as db:
            key = await extraction(db, user, upload, None, object(), FakeGraph())
            put.assert_called_once_with(
                file_content=content,
                object_name=key,
                content_type="application/pdf",
                bucket_name=settings.document_s3_bucket,
            )
            with pytest.raises(HTTPException) as duplicate:
                await extraction(db, user, upload, None, object(), FakeGraph())
            assert duplicate.value.status_code == 409
            assert put.call_count == 1

    # A failed commit must only remove the new object if PostgreSQL did not persist it.
    from app.providers.object_storage import StorageError
    from app.services.verification_service import store_invoice

    for failure in ("upload", "before_commit", "after_commit"):
        with pymupdf.open() as pdf:
            pdf.new_page(width=80 + len(failure), height=100)
            body = pdf.tobytes()
        attempt = UploadFile(
            BytesIO(body),
            filename="a.pdf",
            headers=Headers({"content-type": "application/pdf"}),
        )
        with (
            patch("app.services.verification_service.upload_to_minio") as send,
            patch("app.services.verification_service.cleanup_object") as cleanup,
            patch("app.services.verification_service.AsyncSessionLocal", sessions),
        ):
            async with sessions() as db:
                commit = db.commit

                async def interrupted_commit(failure=failure, commit=commit):
                    if failure == "after_commit":
                        await commit()
                    raise ConnectionError("lost connection")

                if failure == "upload":
                    send.side_effect = StorageError("unavailable")
                    with pytest.raises(HTTPException) as outage:
                        await store_invoice(db, user_id, attempt)
                    assert outage.value.status_code == 503
                else:
                    with (
                        patch.object(db, "commit", interrupted_commit),
                        pytest.raises(ConnectionError),
                    ):
                        await store_invoice(db, user_id, attempt)
                new_key = send.call_args.kwargs["object_name"]
                assert key != new_key
                row = await db.scalar(
                    select(Document).where(Document.object_name == new_key)
                )
                if failure == "after_commit":
                    assert row is not None
                    cleanup.assert_not_called()
                else:
                    assert row is None
                    cleanup.assert_called_once_with(
                        settings.document_s3_bucket, new_key
                    )
