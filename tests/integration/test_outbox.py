"""Run only against an explicitly supplied disposable PostgreSQL database."""

import asyncio
import json
import os
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from app.models import OutboxEvent
from app.services import outbox


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="Dedicated PostgreSQL required"
)
@pytest.mark.parametrize(
    "scenario", ["concurrent", "retry", "transient", "recovery", "stream"]
)
def test_outbox(scenario):
    asyncio.run(exercise(scenario))


async def exercise(scenario):
    schema = "outbox_" + uuid4().hex
    engine = create_async_engine(
        os.environ["TEST_DATABASE_URL"],
        hide_parameters=True,
        connect_args={"server_settings": {"search_path": schema}},
    )
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.execute(CreateSchema(schema))
        await conn.run_sync(OutboxEvent.__table__.create)
    try:
        event_id = uuid4()
        async with sessions.begin() as db:
            db.add(
                OutboxEvent(
                    id=event_id,
                    aggregate_type="invoice",
                    aggregate_id=uuid4(),
                    idempotency_key="invoice-approved:" + str(event_id),
                    event_type="invoice.approved",
                    payload={"version": 3},
                    max_retries=1,
                )
            )

        async def read():
            async with sessions() as db:
                return await db.get(OutboxEvent, event_id)

        client = AsyncMock()
        client.xadd.return_value = b"1-0"

        async def send():
            return await outbox.publish_one(sessions, client, "test")

        if scenario == "concurrent":
            assert sum(await asyncio.gather(send(), send(), send())) == 1
            client.xadd.assert_awaited_once()
            assert not await send()
        elif scenario in {"retry", "transient"}:
            client.xadd.side_effect = RedisError("private credentials")
            async with sessions.begin() as db:
                await db.execute(
                    update(OutboxEvent).values(
                        next_retry_at=func.now() + timedelta(hours=1)
                    )
                )
            assert not await send()

            async def due():
                async with sessions.begin() as db:
                    await db.execute(
                        update(OutboxEvent).values(
                            next_retry_at=func.now() - timedelta(seconds=1)
                        )
                    )

            await due()
            assert await send()
            row = await read()
            assert (
                row.retry_count == 1 and row.next_retry_at and row.status == "pending"
            )
            assert row.last_error == "RedisError" and not row.locked_by
            await due()
            if scenario == "transient":
                client.xadd.side_effect = None
                assert await send()
                assert (await read()).last_error is None
            else:
                assert await send()
                row = await read()
                assert (
                    row.status == "failed"
                    and not row.next_retry_at
                    and not row.published_at
                )
                assert not await send()
                return
        elif scenario == "recovery":
            started = asyncio.Event()

            async def block(*args):
                started.set()
                await asyncio.Future()

            client.xadd.side_effect = block
            task = asyncio.create_task(send())
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            original = await read()
            assert original.status == "processing" and original.locked_by
            assert not await send()
            async with sessions.begin() as db:
                await db.execute(
                    update(OutboxEvent).values(
                        locked_at=func.now() - timedelta(minutes=3)
                    )
                )
            client.xadd.side_effect = None
            assert await send()
            assert client.xadd.await_args_list[0] == client.xadd.await_args_list[1]
            await outbox._finish(sessions, original, RedisError("late sender"))
        else:
            await check_stream(sessions, read, event_id)
        row = await read()
        assert row.status == "published" and row.published_at
        assert not row.locked_by and not row.locked_at and not row.next_retry_at
    finally:
        async with engine.begin() as conn:
            await conn.execute(DropSchema(schema, cascade=True))
        await engine.dispose()


async def check_stream(sessions, read, event_id):
    # Exercise redis-py's real RESP encoding and shutdown without a configured broker.
    messages = []
    disconnected = asyncio.Event()

    async def broker(reader, writer):
        try:
            count = int((await reader.readline())[1:])
            args = []
            for _ in range(count):
                size = int((await reader.readline())[1:])
                args.append((await reader.readexactly(size + 2))[:-2].decode())
            messages.append(args)
            writer.write(b"$3\r\n1-0\r\n")
            await writer.drain()
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            disconnected.set()

    async with await asyncio.start_server(broker, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = SecretStr(f"redis://127.0.0.1:{port}/0")
        async with asyncio.timeout(8):
            async with outbox.publisher(sessions, url, "test"):
                while (await read()).status != "published":
                    await asyncio.sleep(0.03)
            await disconnected.wait()
    assert len(messages) == 1 and messages[0][:3] == ["XADD", "test", "*"]
    args = messages[0]
    fields = dict(zip(args[3::2], args[4::2], strict=True))
    assert fields["event_id"] == str(event_id)
    assert json.loads(fields["payload"]) == {"version": 3}
