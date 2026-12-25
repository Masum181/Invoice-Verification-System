"""PostgreSQL checkpoint lifecycle. Schema creation is an explicit deployment step."""

import asyncio
import sys
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from app.core.config import settings


def checkpoint_conninfo() -> str:
    return make_conninfo(
        host=settings.postgres_host,
        port=settings.postgres_port,
        dbname=settings.postgres_db,
        user=settings.postgres_user,
        password=settings.postgres_password,
        connect_timeout=5,
    )


class _WindowsSaver(PostgresSaver):
    """Psycopg async connections cannot run on Windows Proactor loops."""

    async def aget_tuple(self, config):
        return await asyncio.to_thread(self.get_tuple, config)

    async def aput(self, config, checkpoint, metadata, new_versions):
        return await asyncio.to_thread(
            self.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(self, config, writes, task_id, task_path=""):
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def alist(self, config, **kwargs):
        for item in await asyncio.to_thread(lambda: list(self.list(config, **kwargs))):
            yield item


@asynccontextmanager
async def open_checkpointer(conninfo: str):
    # No connections or schema writes on import. Pools open their first connection on demand.
    options = {
        "conninfo": conninfo,
        "min_size": 0,
        "max_size": 4,
        "open": False,
        "timeout": 10,
        "kwargs": {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    }
    if sys.platform == "win32" and isinstance(
        asyncio.get_running_loop(), asyncio.ProactorEventLoop
    ):
        pool = ConnectionPool(**options)
        await asyncio.to_thread(pool.open)
        try:
            yield _WindowsSaver(pool)
        finally:
            await asyncio.to_thread(pool.close)
    else:
        async with AsyncConnectionPool(**options) as pool:
            yield AsyncPostgresSaver(pool)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Initialize LangGraph checkpoint tables"
    )
    parser.add_argument("--setup", action="store_true", required=True)
    parser.parse_args()
    with PostgresSaver.from_conn_string(checkpoint_conninfo()) as saver:
        saver.setup()
