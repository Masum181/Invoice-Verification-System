"""Lease PostgreSQL outbox rows and deliver them to a Redis stream at least once."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select, update

from app.models import OutboxEvent, OutboxStatus

logger = logging.getLogger(__name__)
LEASE = timedelta(seconds=60)
SEND_TIMEOUT = 10
POLL_SECONDS = 1


async def _claim(sessions):
    # Claim only one event per send. No database lock is held during Redis I/O.
    async with sessions.begin() as db:
        now = func.now()
        due = and_(
            OutboxEvent.status == OutboxStatus.PENDING,
            or_(OutboxEvent.next_retry_at.is_(None), OutboxEvent.next_retry_at <= now),
        )
        abandoned = and_(
            OutboxEvent.status == OutboxStatus.PROCESSING,
            or_(OutboxEvent.locked_at.is_(None), OutboxEvent.locked_at <= now - LEASE),
        )
        event = await db.scalar(
            select(OutboxEvent)
            .where(OutboxEvent.aggregate_type == "invoice", or_(due, abandoned))
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if event is None:
            return None
        event.locked_by = str(uuid4())
        event.locked_at = func.now()
        event.next_retry_at = None
        event.status = OutboxStatus.PROCESSING
        await db.flush()
        db.expunge(event)
        return event


async def _finish(sessions, event, error):
    values = {
        "locked_at": None,
        "locked_by": None,
        "next_retry_at": None,
        "last_error": None,
    }
    if error is None:
        values.update(status=OutboxStatus.PUBLISHED, published_at=func.now())
    else:
        values["last_error"] = type(error).__name__
        if event.retry_count >= event.max_retries:
            values["status"] = OutboxStatus.FAILED
        else:
            delay = timedelta(seconds=min(300, 2 ** min(event.retry_count, 9)))
            values.update(
                status=OutboxStatus.PENDING,
                retry_count=event.retry_count + 1,
                next_retry_at=func.now() + delay,
            )
    async with sessions.begin() as db:
        # A timed-out sender must never overwrite a replacement sender's result.
        result = await db.execute(
            update(OutboxEvent)
            .where(
                OutboxEvent.id == event.id,
                OutboxEvent.status == OutboxStatus.PROCESSING,
                OutboxEvent.locked_by == event.locked_by,
            )
            .values(**values)
        )
        if not result.rowcount:
            logger.warning("Outbox lease changed for event %s", event.id)


async def publish_one(sessions, client, stream):
    event = await _claim(sessions)
    if event is None:
        return False
    try:
        fields = {
            "event_id": str(event.id),
            "idempotency_key": event.idempotency_key,
            "invoice_id": str(event.aggregate_id),
            "event_type": event.event_type,
            "payload": json.dumps(
                event.payload, allow_nan=False, separators=(",", ":")
            ),
        }
        async with asyncio.timeout(SEND_TIMEOUT):
            receipt = await client.xadd(stream, fields)
            if not receipt:
                raise RedisError("Missing Redis acknowledgement")
    except (RedisError, OSError, ValueError, TypeError) as exc:
        logger.warning(
            "Delivery failed for event %s (%s)", event.id, type(exc).__name__
        )
        await _finish(sessions, event, exc)
    else:
        await _finish(sessions, event, None)
    return True


async def _run(sessions, client, stream):
    while True:
        try:
            if await publish_one(sessions, client, stream):
                continue
        except Exception as exc:  # noqa: BLE001 - keep the supervisor alive across database outages
            logger.error("Outbox polling failed (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


@asynccontextmanager
async def publisher(sessions, url, stream):
    if not url:
        yield
        return
    client = Redis.from_url(
        url.get_secret_value(), socket_connect_timeout=5, socket_timeout=5
    )
    task = asyncio.create_task(_run(sessions, client, stream), name="invoice-outbox")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.close(close_connection_pool=True)
