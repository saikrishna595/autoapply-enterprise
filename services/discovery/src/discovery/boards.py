"""ATS response parsing and normalized posting content."""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator

ATS = Literal["greenhouse", "lever", "ashby"]


class Company(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ats: ATS
    slug: str

    @field_validator("slug")
    @classmethod
    def valid_slug(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            raise ValueError("Invalid board slug")
        return value


class PlainText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "tr"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "tr"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def normalize(value: str | None) -> str:
    # Some boards encode the HTML itself in addition to its entities.
    decoded = html.unescape(value or "")
    parser = PlainText()
    parser.feed(decoded)
    parser.close()
    return " ".join("".join(parser.parts).split())


def content_hash(title: str, location: str, description: str) -> str:
    values = [normalize(v) for v in (title, location, description)]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class Posting:
    ats: ATS
    external_id: str
    company_slug: str
    title: str
    location: str
    description: str
    url: str
    content_hash: str


def board_url(company: Company) -> str:
    return {
        "greenhouse": f"https://boards-api.greenhouse.io/v1/boards/{company.slug}/jobs?content=true",
        "lever": f"https://api.lever.co/v0/postings/{company.slug}",
        "ashby": f"https://api.ashbyhq.com/posting-api/job-board/{company.slug}",
    }[company.ats]


def parse_board(company: Company, data: Any) -> list[Posting]:
    rows = data if company.ats == "lever" else data["jobs"]
    if not isinstance(rows, list):
        raise ValueError("Board jobs must be a list")
    postings = []
    for row in rows:
        if company.ats == "greenhouse":
            title, location, description, url = (
                row["title"],
                (row.get("location") or {}).get("name"),
                row.get("content"),
                row["absolute_url"],
            )
        elif company.ats == "lever":
            title, location, description, url = (
                row["text"],
                (row.get("categories") or {}).get("location"),
                row.get("description") or row.get("descriptionPlain"),
                row["hostedUrl"],
            )
        else:
            title, location, description, url = (
                row["title"],
                row.get("location"),
                row.get("descriptionHtml") or row.get("descriptionPlain"),
                row["jobUrl"],
            )
        external_id = str(row["id"])
        title, location, description = map(normalize, (title, location, description))
        if not external_id or not title or not isinstance(url, str) or not url:
            raise ValueError("Missing posting identity, title or URL")
        postings.append(
            Posting(
                company.ats,
                external_id,
                company.slug,
                title,
                location,
                description,
                url,
                content_hash(title, location, description),
            )
        )
    return postings
