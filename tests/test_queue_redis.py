"""Redis Streams queue reliability tests against the Compose Redis instance."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from redis.asyncio import from_url

from autoapply_queue import RedisQueueClient, dlq_stream_name, validate_redis_url
from db import Settings
from schemas import JobDiscoveredEvent, JobDiscoveredPayload


def test_validate_redis_url_schemes() -> None:
    assert validate_redis_url("redis://localhost:6379/0").startswith("redis://")
    assert validate_redis_url("rediss://user:pass@upstash.io:6379/0").startswith("rediss://")
    with pytest.raises(ValueError):
        validate_redis_url("http://localhost:6379/0")


async def test_consumer_group_idempotent_and_reclaim_after_crash(settings: Settings) -> None:
    """A message left unacked by a dead consumer is reclaimed via XAUTOCLAIM."""
    suffix = uuid.uuid4().hex[:8]
    stream = f"test:jobs:{suffix}"
    dlq = dlq_stream_name(stream)
    group = f"grp:{suffix}"

    raw_redis = from_url(str(settings.redis_url), decode_responses=True)
    queue = RedisQueueClient(client=raw_redis, min_idle_ms=100, max_retries=3)

    try:
        # Idempotent group creation (second call tolerates BUSYGROUP).
        await queue.ensure_group(stream, group)
        await queue.ensure_group(stream, group)

        event = JobDiscoveredEvent(
            payload=JobDiscoveredPayload(
                job_id=uuid.uuid4(),
                ats="greenhouse",
                external_id=f"gh-{suffix}",
                company_slug="acme",
                content_hash=f"hash-{suffix}",
            )
        )
        msg_id = await queue.publish(stream, event)

        # Consumer 1 reads the message and crashes before ack.
        first_batch = await queue.consume(stream, group, "consumer-dead", count=1, block_ms=500)
        assert len(first_batch) == 1
        assert first_batch[0].message_id == msg_id
        assert first_batch[0].reclaimed is False
        assert first_batch[0].delivery_count == 1
        assert first_batch[0].envelope.event_id == event.event_id

        # Wait past min_idle_ms so consumer-alive can reclaim it.
        await asyncio.sleep(0.15)

        reclaimed_batch = await queue.consume(
            stream, group, "consumer-alive", count=1, block_ms=500
        )
        assert len(reclaimed_batch) == 1
        assert reclaimed_batch[0].message_id == msg_id
        assert reclaimed_batch[0].reclaimed is True
        assert reclaimed_batch[0].delivery_count == 2
        assert reclaimed_batch[0].envelope.event_id == event.event_id

        # Ack after successful processing -> no more pending or reclaimable messages.
        await queue.ack(stream, group, msg_id)
        await asyncio.sleep(0.15)
        empty_batch = await queue.consume(stream, group, "consumer-alive", count=1, block_ms=50)
        assert empty_batch == []
        assert await raw_redis.xlen(dlq) == 0
    finally:
        await raw_redis.delete(stream, dlq)
        await raw_redis.aclose()


async def test_message_exceeding_retry_cap_lands_in_dlq(settings: Settings) -> None:
    """After exceeding max_retries deliveries, the message moves to <stream>.dlq."""
    suffix = uuid.uuid4().hex[:8]
    stream = f"test:dlq:{suffix}"
    dlq = dlq_stream_name(stream)
    group = f"grp:{suffix}"

    raw_redis = from_url(str(settings.redis_url), decode_responses=True)
    # max_retries=2 -> deliveries 1 and 2 are returned; delivery 3 exceeds cap -> DLQ.
    queue = RedisQueueClient(client=raw_redis, min_idle_ms=50, max_retries=2)

    try:
        event = JobDiscoveredEvent(
            payload=JobDiscoveredPayload(
                job_id=uuid.uuid4(),
                ats="lever",
                external_id=f"lv-{suffix}",
                company_slug="beta",
                content_hash=f"hash-{suffix}",
            )
        )
        msg_id = await queue.publish(stream, event)

        # Delivery 1
        b1 = await queue.consume(stream, group, "worker-1", count=1, block_ms=500)
        assert len(b1) == 1 and b1[0].delivery_count == 1

        # Delivery 2 (reclaimed)
        await asyncio.sleep(0.08)
        b2 = await queue.consume(stream, group, "worker-2", count=1, block_ms=500)
        assert len(b2) == 1 and b2[0].delivery_count == 2 and b2[0].reclaimed is True

        # Delivery 3 exceeds max_retries=2 -> moved to DLQ and acked on source stream.
        await asyncio.sleep(0.08)
        b3 = await queue.consume(stream, group, "worker-3", count=1, block_ms=50)
        assert b3 == []

        dlq_entries = await raw_redis.xrange(dlq)
        assert len(dlq_entries) == 1
        _dlq_id, dlq_fields = dlq_entries[0]
        assert dlq_fields["source_stream"] == stream
        assert dlq_fields["source_message_id"] == msg_id
        assert dlq_fields["event_id"] == str(event.event_id)
        assert dlq_fields["reason"] == "max_retries_exceeded"
        assert int(dlq_fields["delivery_count"]) == 3

        # Original message was acknowledged and is no longer pending.
        pending = await raw_redis.xpending_range(stream, group, min="-", max="+", count=10)
        assert pending == []
    finally:
        await raw_redis.delete(stream, dlq)
        await raw_redis.aclose()


async def test_malformed_message_lands_in_dlq(settings: Settings) -> None:
    """Malformed stream payloads are moved directly to <stream>.dlq."""
    suffix = uuid.uuid4().hex[:8]
    stream = f"test:bad:{suffix}"
    dlq = dlq_stream_name(stream)
    group = f"grp:{suffix}"

    raw_redis = from_url(str(settings.redis_url), decode_responses=True)
    queue = RedisQueueClient(client=raw_redis, min_idle_ms=50, max_retries=3)

    try:
        await queue.ensure_group(stream, group)
        await raw_redis.xadd(stream, {"event": "{not-valid-json"})

        batch = await queue.consume(stream, group, "worker-1", count=1, block_ms=100)
        assert batch == []

        dlq_entries = await raw_redis.xrange(dlq)
        assert len(dlq_entries) == 1
        assert dlq_entries[0][1]["reason"] == "malformed_envelope"
    finally:
        await raw_redis.delete(stream, dlq)
        await raw_redis.aclose()
