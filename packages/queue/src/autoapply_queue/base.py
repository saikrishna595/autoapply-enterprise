"""Async queue client abstraction and message wrapper."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from schemas import EventEnvelope, RawEventEnvelope


@dataclass(frozen=True, slots=True)
class QueueMessage:
    """A delivered queue message awaiting explicit acknowledgement.

    Phase 2 note: deduplication by ``envelope.event_id`` is NOT implemented yet.
    Consumers MUST tolerate at-least-once redelivery.
    """

    message_id: str
    stream: str
    envelope: RawEventEnvelope
    delivery_count: int
    reclaimed: bool = False


class QueueClient(ABC):
    """Abstract async queue interface for publishing, consuming, and acking events."""

    @abstractmethod
    async def publish(
        self, stream: str, event: EventEnvelope[Any], *, maxlen: int | None = None
    ) -> str:
        """Publish an event envelope to ``stream`` and return its broker message id."""

    @abstractmethod
    async def consume(
        self,
        stream: str,
        group: str,
        consumer: str,
        *,
        count: int = 10,
        block_ms: int = 1000,
    ) -> list[QueueMessage]:
        """Read (and reclaim stale) messages for ``consumer`` in ``group``.

        Implementations MUST NOT auto-acknowledge messages; callers must call
        :meth:`ack` only after successful processing.
        """

    @abstractmethod
    async def ack(self, stream: str, group: str, message_id: str) -> None:
        """Acknowledge successful processing of ``message_id``."""
