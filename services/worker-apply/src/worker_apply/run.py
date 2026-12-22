"""Claim applications continuously, using Redis messages as wake-up hints."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from autoapply_queue import RedisQueueClient
from db import build_engine, build_session_factory
from llm import EmbeddingConfig, GeminiFlashClient
from storage import S3StorageClient
from worker_apply.processor import claim_next_application, process_application

logger = logging.getLogger(__name__)


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    worker_database_url: str = Field(repr=False)
    redis_url: str = "redis://localhost:6379/0"
    dry_run: bool = True
    max_daily_applications: int = Field(default=20, ge=1)
    gemini_api_key: str | None = Field(default=None, repr=False)
    gemini_model: str = "gemini-2.5-flash"
    embedding_model: str = "text-embedding-004"
    embedding_dimension: int = Field(default=768, ge=1)
    llm_max_concurrency: int = Field(default=4, ge=1)
    llm_resume_char_limit: int = Field(default=20000, ge=1)
    llm_job_char_limit: int = Field(default=30000, ge=1)
    s3_endpoint_url: str | None = None
    s3_access_key_id: str | None = Field(default=None, repr=False)
    s3_secret_access_key: str | None = Field(default=None, repr=False)
    s3_region: str = "us-east-1"
    s3_bucket: str = "autoapply-assets"


async def serve() -> None:
    cfg = WorkerSettings()
    engine = build_engine(cfg.worker_database_url)
    factory = build_session_factory(engine)
    queue = RedisQueueClient(cfg.redis_url)
    storage = S3StorageClient(
        bucket=cfg.s3_bucket,
        endpoint_url=cfg.s3_endpoint_url,
        access_key_id=cfg.s3_access_key_id,
        secret_access_key=cfg.s3_secret_access_key,
        region_name=cfg.s3_region,
    )
    llm = GeminiFlashClient(
        api_key=cfg.gemini_api_key,
        model_name=cfg.gemini_model,
        embedding_config=EmbeddingConfig(
            model_name=cfg.embedding_model, dimension=cfg.embedding_dimension
        ),
        max_concurrency=cfg.llm_max_concurrency,
        resume_char_limit=cfg.llm_resume_char_limit,
        job_char_limit=cfg.llm_job_char_limit,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    stream, group = "applications.queued", "application-workers"
    consumer = f"{socket.gethostname()}-{os.getpid()}"
    try:
        while not stop.is_set():
            claimed = await claim_next_application(factory)
            if claimed:
                await process_application(
                    factory,
                    *claimed,
                    storage,
                    llm,
                    dry_run=cfg.dry_run,
                    max_daily=cfg.max_daily_applications,
                )
                continue
            try:
                messages = await queue.consume(stream, group, consumer, count=10, block_ms=10000)
                for message in messages:
                    await queue.ack(stream, group, message.message_id)
            except Exception as exc:
                logger.warning("worker_wakeup_failed", extra={"error_type": type(exc).__name__})
                try:
                    await asyncio.wait_for(stop.wait(), timeout=10)
                except TimeoutError:
                    pass
    finally:
        await queue.close()
        await engine.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())


if __name__ == "__main__":
    main()
