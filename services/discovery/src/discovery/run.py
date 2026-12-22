"""Run one discovery pass with python -m discovery.run."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict
from pathlib import Path

import httpx

from autoapply_queue import RedisQueueClient
from db import DiscoverySettings, build_engine, build_session_factory
from discovery.boards import Company
from discovery.poller import poll_boards
from discovery.store import publish_pending, upsert_jobs

logger = logging.getLogger(__name__)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = {"level": record.levelname, "message": record.getMessage()}
        for key in ("ats", "company_slug", "error_type", "job_id", "counts", "published", "failed"):
            if hasattr(record, key):
                fields[key] = getattr(record, key)
        return json.dumps(fields)


async def run(args: argparse.Namespace) -> int:
    settings = DiscoverySettings()
    companies = [Company.model_validate(item) for item in json.loads(args.companies.read_text())]
    if not companies:
        raise ValueError("At least one company is required")
    engine = build_engine(
        settings.discovery_database_url,
        disable_prepared_statements=settings.db_disable_prepared_statements,
    )
    queue = RedisQueueClient(str(settings.redis_url))
    try:
        async with httpx.AsyncClient() as client:
            postings, failures = await poll_boards(companies, client, concurrency=args.concurrency)
        factory = build_session_factory(engine)
        counts = await upsert_jobs(factory, postings)
        published, failed = await publish_pending(factory, queue, max_events=args.max_events)
        logger.info(
            "discovery_complete",
            extra={"counts": asdict(counts), "published": published, "failed": failed},
        )
        return int(failures == len(companies) or failed > 0)
    finally:
        await queue.close()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll ATS boards once")
    parser.add_argument("--companies", type=Path, default=Path("config/companies.json"))
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--max-events", type=int, default=200)
    args = parser.parse_args()
    if args.concurrency < 1 or args.max_events < 0:
        parser.error("concurrency must be positive and max-events nonnegative")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
