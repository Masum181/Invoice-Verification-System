import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.config import Settings, settings
from app.services import outbox
from app.services import verification_service as service


def test_publisher_disabled():
    async def run():
        with patch.object(outbox.Redis, "from_url") as factory:
            async with outbox.publisher(None, None, "test"):
                factory.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(
    "url",
    [
        "http://host",
        "redis:///0",
        "redis://host/one",
        "redis://host:0",
        "redis://host/1?socket_timeout=0",
    ],
)
def test_invalid_broker_settings(url):
    with pytest.raises(ValidationError):
        Settings.model_validate({**settings.model_dump(), "outbox_redis_url": url})


@pytest.mark.parametrize("cancel", [True, False])
def test_graph_lifetime(cancel):
    async def run():
        started = asyncio.Event()
        finished = asyncio.Event()

        async def wait(*args, **kwargs):
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

        graph = AsyncMock()
        graph.aget_state.return_value = SimpleNamespace(values={}, next=())
        graph.ainvoke.side_effect = wait
        invoice = SimpleNamespace(id=uuid4())
        with (
            patch.object(service, "store_invoice", return_value=invoice) as save,
            patch.object(settings, "workflow_timeout_seconds", 5 if cancel else 0.05),
        ):
            task = asyncio.create_task(
                service.extraction(
                    None,
                    SimpleNamespace(id=uuid4()),
                    None,
                    None,
                    None,
                    graph,
                    context=object(),
                )
            )
            await asyncio.wait_for(started.wait(), 2)
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(HTTPException) as exc:
                    await task
                assert exc.value.status_code == 504
                assert exc.value.headers["Location"].endswith(str(invoice.id))
            assert finished.is_set()
            save.assert_awaited_once()

    asyncio.run(run())
