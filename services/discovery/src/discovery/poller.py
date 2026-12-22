"""Bounded asynchronous board fetching with retry and per-board failures."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

from discovery.boards import Company, Posting, board_url, parse_board

logger = logging.getLogger(__name__)
USER_AGENT = "autoapply-enterprise-discovery/0.1 (job board polling)"


def retry_delay(value: str | None, attempt: int) -> float:
    if value:
        try:
            return max(0, float(value))
        except ValueError:
            try:
                return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
            except (ValueError, TypeError, OverflowError):
                pass
    return random.uniform(0, min(30, 2**attempt))


async def poll_boards(
    companies: list[Company],
    client: httpx.AsyncClient,
    *,
    concurrency: int = 4,
    attempts: int = 4,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[list[Posting], int]:
    if concurrency < 1 or attempts < 1:
        raise ValueError("concurrency and attempts must be positive")
    semaphore = asyncio.Semaphore(concurrency)

    async def fetch(company: Company) -> list[Posting] | None:
        async with semaphore:
            try:
                for attempt in range(attempts):
                    response = await client.get(
                        board_url(company), headers={"User-Agent": USER_AGENT}, timeout=15
                    )
                    if response.status_code == 429 or 500 <= response.status_code < 600:
                        if attempt + 1 < attempts:
                            await sleep(retry_delay(response.headers.get("Retry-After"), attempt))
                            continue
                    response.raise_for_status()
                    return parse_board(company, response.json())
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
                logger.warning(
                    "board_poll_failed",
                    extra={
                        "ats": company.ats,
                        "company_slug": company.slug,
                        "error_type": type(exc).__name__,
                    },
                )
        return None

    results = await asyncio.gather(*(fetch(company) for company in companies))
    return [p for result in results if result is not None for p in result], sum(
        result is None for result in results
    )
