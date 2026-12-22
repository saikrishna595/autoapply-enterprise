"""Browser adapters for supported application forms."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import Page

from schemas import UserProfile

Answer = Callable[[str], Awaitable[str]]


class ActionRequired(Exception):
    """A form requires human action."""


class BaseATSAdapter(ABC):
    allowed_hosts: tuple[str, ...] = ()

    def __init__(self, *, allow_local: bool = False) -> None:
        self.allow_local = allow_local

    def validate_url(self, url: str) -> None:
        parsed = urlparse(url)
        if self.allow_local and parsed.scheme == "file":
            return
        if parsed.scheme != "https" or parsed.hostname not in self.allowed_hosts:
            raise ValueError("Unsupported application URL")

    async def check_action(self, page: Page) -> None:
        selectors = (
            'iframe[src*="recaptcha"]',
            'iframe[src*="hcaptcha"]',
            "[data-sitekey]",
            'input[autocomplete="one-time-code"]',
            'input[name*="otp" i]',
            '[class*="captcha" i]',
        )
        for selector in selectors:
            locator = page.locator(selector)
            if await locator.count() and await locator.first.is_visible():
                raise ActionRequired()

    async def fill_form(
        self,
        page: Page,
        *,
        url: str,
        full_name: str,
        email: str,
        profile: UserProfile,
        resume_path: Path,
        answer: Answer,
        dry_run: bool,
    ) -> bytes:
        self.validate_url(url)
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await self.check_action(page)
        await self.fill_fields(page, full_name, email, profile, resume_path, answer)
        await self.check_action(page)
        # A form we cannot complete needs human review, including in dry runs.
        incomplete = await page.evaluate("""() => Array.from(document.querySelectorAll(
            'input:required, textarea:required, select:required'
        )).some(el => !el.disabled && el.getClientRects().length > 0 && !el.validity.valid)""")
        if incomplete:
            raise ActionRequired()
        screenshot = await page.screenshot(full_page=True)
        if not dry_run:
            await self.submit(page)
        return screenshot

    async def fill_fields(
        self,
        page: Page,
        full_name: str,
        email: str,
        profile: UserProfile,
        resume_path: Path,
        answer: Answer,
    ) -> None:
        fields = [
            (r"^(full name|name)$", full_name),
            (r"^first name$", full_name.split(" ", 1)[0]),
            (r"^last name$", full_name.split(" ", 1)[-1]),
            (r"^email( address)?$", email),
            (r"^(phone|phone number)$", profile.phone),
            (r"^linkedin( url| profile)?$", profile.linkedin_url),
            (r"^github( url| profile)?$", profile.github_url),
            (r"^(website|portfolio)( url)?$", profile.portfolio_url),
            (r"^location$", profile.location),
        ]
        for label, value in fields:
            if value:
                locator = page.get_by_label(re.compile(r"^\s*" + label[1:-1] + r"\s*$", re.I)).first
                if await locator.count() and await locator.is_visible():
                    await locator.fill(value)
        if profile.work_authorization:
            locator = page.get_by_label(re.compile(r"^\s*work authorization\b", re.I)).first
            if await locator.count() and await locator.is_visible():
                if await locator.evaluate("el => el.tagName === 'SELECT'"):
                    options = await locator.locator("option").all_text_contents()
                    match = next(
                        (
                            o
                            for o in options
                            if o.strip().casefold() == profile.work_authorization.casefold()
                        ),
                        None,
                    )
                    if match:
                        await locator.select_option(label=match)
        upload = page.locator('input[type="file"]').first
        if await upload.count():
            await upload.set_input_files(str(resume_path))
        # Only text controls with an accessible label are sent to the answer callback.
        controls = page.locator('textarea, input[type="text"], input:not([type])')
        for i in range(await controls.count()):
            control = controls.nth(i)
            if not await control.is_visible() or await control.input_value():
                continue
            label = await control.evaluate("""el => (
                el.labels?.[0]?.innerText || el.getAttribute('aria-label') || ''
            ).trim()""")
            if label:
                await control.fill(await answer(label))

    @abstractmethod
    async def submit(self, page: Page) -> None: ...


class GreenhouseAdapter(BaseATSAdapter):
    allowed_hosts = ("boards.greenhouse.io", "job-boards.greenhouse.io")

    async def submit(self, page: Page) -> None:
        await page.get_by_role(
            "button", name=re.compile(r"submit application|^submit$", re.I)
        ).click()


class LeverAdapter(BaseATSAdapter):
    allowed_hosts = ("jobs.lever.co",)

    async def submit(self, page: Page) -> None:
        await page.get_by_role(
            "button", name=re.compile(r"submit application|^submit$", re.I)
        ).click()


class AshbyAdapter(BaseATSAdapter):
    allowed_hosts = ("jobs.ashbyhq.com",)

    async def submit(self, page: Page) -> None:
        await page.get_by_role(
            "button", name=re.compile(r"submit application|^submit$", re.I)
        ).click()


ADAPTERS = {"greenhouse": GreenhouseAdapter, "lever": LeverAdapter, "ashby": AshbyAdapter}
