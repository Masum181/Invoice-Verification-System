import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI

import app.models
from app.agents.checkpoints import checkpoint_conninfo, open_checkpointer
from app.agents.context import build_invoice_context
from app.agents.graph import build_invoice_graph
from app.api.v1.router import api_router
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.exception_handlers import register_exception_handlers
from app.middleware.request_size import RequestSizeMiddleware
from app.providers.llm_providers import build_ollama_model, groq_model, vlm_model
from app.providers.object_storage import close_storage, ensure_bucket
from app.services.outbox import publisher
from app.utils.logger import configure_logging


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    async with AsyncExitStack() as resources:
        # AsyncExitStack manages multiple synchronous and asynchronous context managers
        # in a single scope, ensuring automatic resource cleanup (in reverse order),
        # even when exceptions occur. Useful for managing resources dynamically.
        resources.push_async_callback(engine.dispose)
        resources.callback(close_storage)
        if settings.MINIO_ROOT_USER:
            await asyncio.to_thread(ensure_bucket)
        else:
            logging.getLogger(__name__).warning(
                "Storage disabled. Configure both MinIO credentials for uploads."
            )
        async_client = await resources.enter_async_context(
            httpx.AsyncClient(timeout=60)
        )
        app.state.vlm_model = vlm_model(async_client)
        app.state.llm_model = None
        if settings.provider == "ollama":
            ollama = build_ollama_model()
            # ChatOllama owns both transports and exposes no combined close method.
            resources.callback(ollama._client.close)
            resources.push_async_callback(ollama._async_client.close)
            app.state.llm_model = ollama
        elif settings.provider == "groq":
            sync_client = resources.enter_context(
                httpx.Client(timeout=settings.llm_timeout_seconds)
            )
            app.state.llm_model = groq_model(sync_client, async_client)
        else:
            logging.getLogger(__name__).warning(
                "Text model disabled. Set PROVIDER to enable it."
            )
        saver = await resources.enter_async_context(
            open_checkpointer(checkpoint_conninfo())
        )
        app.state.invoice_graph = build_invoice_graph(saver)
        app.state.invoice_context = build_invoice_context(
            AsyncSessionLocal, app.state.vlm_model, app.state.llm_model
        )
        await resources.enter_async_context(
            publisher(
                AsyncSessionLocal, settings.outbox_redis_url, settings.outbox_stream
            )
        )
        try:
            yield
        finally:
            app.state.invoice_graph = None
            app.state.invoice_context = None
            app.state.llm_model = None
            app.state.vlm_model = None


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(RequestSizeMiddleware)
register_exception_handlers(app)
app.include_router(api_router, prefix="/api/v1")
