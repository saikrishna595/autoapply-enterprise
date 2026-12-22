"""Redis Streams QueueClient compatible with Upstash Redis (redis:// and rediss://).

Supported Redis commands used by this module (all documented as supported by Upstash):
    - XGROUP CREATE <stream> <group> <id> MKSTREAM
    - XADD
    - XREADGROUP
    - XAUTOCLAIM
    - XPENDING
    - XACK
    - PING

TLS note:
    ``rediss://`` URLs use ``redis.asyncio.from_url`` defaults with full TLS
    certificate verification enabled — certificate verification is never disabled.

Phase 2 note:
    Deduplication by ``event.event_id`` is intentionally NOT implemented here.
    Consumers MUST tolerate at-least-once redelivery.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis, from_url
from redis.exceptions import ResponseError

from autoapply_queue.base import QueueClient, QueueMessage
from schemas import EventEnvelope, RawEventEnvelope

logger = logging.getLogger(__name__)


def dlq_stream_name(stream: str) -> str:
    """Return the dead-letter stream name for ``stream``."""
    return f"{stream}.dlq"


def validate_redis_url(redis_url: str) -> str:
    """Validate that a Redis URL uses ``redis://`` or ``rediss://``."""
    if not (redis_url.startswith("redis://") or redis_url.startswith("rediss://")):
        raise ValueError("REDIS_URL must start with 'redis://' or 'rediss://'.")
    return redis_url


class RedisQueueClient(QueueClient):
    """Reliable async queue client backed by Redis Streams consumer groups."""

    def __init__(
        self,
        redis_url: str | None = None,
        *,
        client: Redis | None = None,
        min_idle_ms: int = 30_000,
        max_retries: int = 3,
    ) -> None:
        if client is None:
            if not redis_url:
                raise ValueError("Either redis_url or client must be provided.")
            validate_redis_url(redis_url)
            # Uses default TLS certificate verification for rediss:// URLs.
            self._redis: Redis = from_url(redis_url, decode_responses=True)
            self._owns_client = True
        else:
            self._redis = client
            self._owns_client = False

        if min_idle_ms < 0:
            raise ValueError("min_idle_ms must be >= 0.")
        if max_retries < 1:
            raise ValueError("max_retries must be >= 1.")

        self.min_idle_ms = min_idle_ms
        self.max_retries = max_retries

    async def ping(self) -> bool:
        """Return True if Redis responds to PING."""
        return bool(await self._redis.ping())

    async def close(self) -> None:
        """Close the underlying Redis client if owned by this instance."""
        if self._owns_client:
            await self._redis.aclose()

    async def ensure_group(self, stream: str, group: str, *, start_id: str = "0") -> None:
        """Idempotently create a consumer group with MKSTREAM, tolerating BUSYGROUP."""
        try:
            await self._redis.xgroup_create(stream, group, id=start_id, mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def publish(
        self, stream: str, event: EventEnvelope[Any], *, maxlen: int | None = None
    ) -> str:
        """Publish an event envelope to ``stream`` via XADD."""
        fields: dict[str, str] = {
            "event_id": str(event.event_id),
            "type": event.type,
            "event": event.model_dump_json(),
        }
        if maxlen is not None and maxlen < 1:
            raise ValueError("maxlen must be positive")
        message_id = await self._redis.xadd(stream, fields, maxlen=maxlen, approximate=True)
        return str(message_id)

    async def _get_delivery_count(self, stream: str, group: str, message_id: str) -> int:
        entries = await self._redis.xpending_range(
            name=stream,
            groupname=group,
            min=message_id,
            max=message_id,
            count=1,
        )
        if not entries:
            return 1
        return int(entries[0]["times_delivered"])

    async def _move_to_dlq(
        self,
        *,
        stream: str,
        group: str,
        message_id: str,
        fields: dict[str, Any],
        delivery_count: int,
        reason: str,
    ) -> None:
        target = dlq_stream_name(stream)
        dlq_fields: dict[str, str] = {
            "event_id": str(fields.get("event_id", "")),
            "type": str(fields.get("type", "")),
            "event": str(fields.get("event", "")),
            "source_stream": stream,
            "source_group": group,
            "source_message_id": message_id,
            "delivery_count": str(delivery_count),
            "reason": reason,
            "dlq_at": datetime.now(UTC).isoformat(),
        }
        await self._redis.xadd(target, dlq_fields)
        await self._redis.xack(stream, group, message_id)
        logger.warning(
            "queue_message_dead_lettered",
            extra={
                "stream": stream,
                "dlq_stream": target,
                "message_id": message_id,
                "delivery_count": delivery_count,
                "reason": reason,
            },
        )

    def _parse_envelope(self, fields: dict[str, Any]) -> RawEventEnvelope:
        raw_json = fields.get("event")
        if not raw_json or not isinstance(raw_json, str):
            raise ValueError("Missing serialized 'event' field in stream entry.")
        return RawEventEnvelope.model_validate_json(raw_json)

    async def _handle_entry(
        self,
        *,
        stream: str,
        group: str,
        message_id: str,
        fields: dict[str, Any],
        reclaimed: bool,
    ) -> QueueMessage | None:
        # Phase 2 stub: deduplication by event_id would run here before processing.
        # Consumers MUST tolerate at-least-once redelivery.
        delivery_count = await self._get_delivery_count(stream, group, message_id)

        if delivery_count > self.max_retries:
            await self._move_to_dlq(
                stream=stream,
                group=group,
                message_id=message_id,
                fields=fields,
                delivery_count=delivery_count,
                reason="max_retries_exceeded",
            )
            return None

        try:
            envelope = self._parse_envelope(fields)
        except (ValidationError, ValueError):
            await self._move_to_dlq(
                stream=stream,
                group=group,
                message_id=message_id,
                fields=fields,
                delivery_count=delivery_count,
                reason="malformed_envelope",
            )
            return None

        return QueueMessage(
            message_id=message_id,
            stream=stream,
            envelope=envelope,
            delivery_count=delivery_count,
            reclaimed=reclaimed,
        )

    async def consume(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 1000,
    ) -> list[QueueMessage]:
        """Reclaim stale pending messages with XAUTOCLAIM, then read new messages via XREADGROUP.

        Messages whose delivery count exceeds ``self.max_retries`` are moved to
        ``<stream>.dlq`` and acknowledged on the source stream.

        Callers must invoke :meth:`ack` only after successful processing.
        """
        await self.ensure_group(stream, group)
        messages: list[QueueMessage] = []

        # 1. Reclaim stale pending messages from dead/stalled consumers.
        cursor = "0-0"
        while len(messages) < count:
            remaining = count - len(messages)
            reclaim_result = await self._redis.xautoclaim(
                name=stream,
                groupname=group,
                consumername=consumer,
                min_idle_time=self.min_idle_ms,
                start_id=cursor,
                count=remaining,
            )
            next_cursor = str(reclaim_result[0])
            claimed_entries = reclaim_result[1] or []
            for raw_id, fields in claimed_entries:
                msg = await self._handle_entry(
                    stream=stream,
                    group=group,
                    message_id=str(raw_id),
                    fields=fields,
                    reclaimed=True,
                )
                if msg is not None:
                    messages.append(msg)
            if next_cursor == "0-0" or not claimed_entries:
                break
            cursor = next_cursor

        # 2. Read new messages if capacity remains.
        if len(messages) < count:
            remaining = count - len(messages)
            read_block = block_ms if not messages else 0
            response = await self._redis.xreadgroup(
                groupname=group,
                consumername=consumer,
                streams={stream: ">"},
                count=remaining,
                block=read_block if read_block > 0 else None,
            )
            for _stream_name, entries in response or []:
                for raw_id, fields in entries:
                    msg = await self._handle_entry(
                        stream=stream,
                        group=group,
                        message_id=str(raw_id),
                        fields=fields,
                        reclaimed=False,
                    )
                    if msg is not None:
                        messages.append(msg)

        return messages

    async def ack(self, stream: str, group: str, message_id: str) -> None:
        """Acknowledge ``message_id`` after successful processing via XACK."""
        await self._redis.xack(stream, group, message_id)
