"""Lever: the whole description is in the listing, so a job's detail needs no request."""

from __future__ import annotations

from jobbot_engine.model import Listing, SourceKind
from jobbot_engine.sources.base import (
    Detail,
    Json,
    answer_list,
    every_place,
    items,
    obj,
    objs,
    text,
    timestamp,
)
from jobbot_engine.sources.html import strip
from jobbot_engine.sources.http import Http

API = "https://api.lever.co/v0/postings"
# Jobs an answer holds. Lever's jobs carry their whole description, ~14 KB each: Veeva's 865 were 12.2 MB in
# one answer on 2026-11-26, past the 10 MB cap. 250 is ~3.5 MB, and one ask for nearly every board.
PAGE = 250
MOST_PAGES = 40  # 10,000 jobs: more than any board has, and a stop if one keeps answering full pages


def _description(job: Json) -> str:
    """The opening, then each list under its heading, then the closing text.

    The lists are where a posting's requirements usually are, so they're part of what the rules read.
    """
    parts = [text(job.get("descriptionPlain")) or strip(text(job.get("description")))]
    for section in objs(job.get("lists")):
        parts.append(f"{text(section.get('text'))}\n{strip(text(section.get('content')))}")
    parts.append(text(job.get("additionalPlain")))
    return "\n\n".join(part.strip() for part in parts if part.strip())


def _places(job: Json) -> str:
    """Every place the job is in (`allLocations` starts with `location`), else its country."""
    categories = obj(job.get("categories"))
    every = [text(categories.get("location")), *map(text, items(categories.get("allLocations")))]
    return every_place(every) or text(job.get("country"))


class Lever:
    kind: SourceKind = "lever"

    def openings(self, org: str, company: str, http: Http) -> list[Listing]:
        what = f"{company}'s Lever board"
        jobs: dict[str, Json] = {}  # by id: a job added between two asks shifts the next page by one
        for number in range(MOST_PAGES):
            params = {"mode": "json", "skip": str(number * PAGE), "limit": str(PAGE)}
            page = answer_list(http.get_json(f"{API}/{org}", params, what=what), what)
            for job in page:
                jobs.setdefault(text(job.get("id")), job)
            if len(page) < PAGE:
                break
        return [
            Listing(
                source_id=f"lever:{org}",
                kind="lever",
                org=org,
                external_id=text(job.get("id")),
                company=company,
                title=text(job.get("text")),
                location=_places(job),
                url=text(job.get("hostedUrl")),
                posted_at=timestamp(job.get("createdAt")),
                description=_description(job),
            )
            for job in jobs.values()
        ]

    def detail(self, listing: Listing, http: Http) -> Detail:
        # Lever's apply link is always the job's link with /apply after it.
        return Detail(
            description=listing.description or "",
            apply_url=f"{listing.url}/apply",
            posted_at=listing.posted_at,
            deadline=None,
            location=None,
        )
