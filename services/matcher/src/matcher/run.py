"""Consume discovery events until stopped."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import socket

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from autoapply_queue import RedisQueueClient
from db import build_engine, build_session_factory
from llm import GeminiFlashClient
from matcher.handler import ScoreCounter, handle_event
from schemas import JobDiscoveredEvent

logger = logging.getLogger(__name__)


class MatcherSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    matcher_database_url: str
    redis_url: str = "redis://localhost:6379/0"
    match_threshold: int = 75
    gemini_api_key: str | None = Field(default=None, repr=False)
    gemini_model: str = "gemini-2.5-flash"
    llm_max_concurrency: int = Field(default=4, ge=1)
    llm_resume_char_limit: int = Field(default=20000, ge=1)
    llm_job_char_limit: int = Field(default=30000, ge=1)


async def serve(max_scores: int | None = None) -> None:
    cfg = MatcherSettings()
    engine = build_engine(cfg.matcher_database_url)
    factory = build_session_factory(engine)
    queue = RedisQueueClient(cfg.redis_url)
    llm = GeminiFlashClient(
        api_key=cfg.gemini_api_key,
        model_name=cfg.gemini_model,
        max_concurrency=cfg.llm_max_concurrency,
        resume_char_limit=cfg.llm_resume_char_limit,
        job_char_limit=cfg.llm_job_char_limit,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    group, consumer = "matcher", f"{socket.gethostname()}-{os.getpid()}"
    stream = "jobs.discovered"
    scores = ScoreCounter()
    try:
        await queue.ensure_group(stream, group)
        while not stop.is_set() and (max_scores is None or scores.count < max_scores):
            messages = await queue.consume(stream, group, consumer, count=1, block_ms=1000)
            for message in messages:
                try:
                    event = JobDiscoveredEvent.model_validate(message.envelope.model_dump())
                    await handle_event(
                        event,
                        factory,
                        llm,
                        queue,
                        consumer_group=group,
                        threshold=cfg.match_threshold,
                        scores=scores,
                    )
                except Exception as exc:
                    logger.warning(
                        "matcher_message_failed", extra={"error_type": type(exc).__name__}
                    )
                    continue
                await queue.ack(stream, group, message.message_id)
    finally:
        await queue.close()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-scores", type=int)
    args = parser.parse_args()
    if args.max_scores is not None and args.max_scores < 1:
        parser.error("--max-scores must be positive")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve(args.max_scores))


if __name__ == "__main__":
    main()
