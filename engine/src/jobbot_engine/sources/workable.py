"""Workable: a company's whole board in one answer, descriptions included, so a job's detail needs no request.

This is the feed Workable gives companies to show their jobs on their own site: public, with no sign-in, and
its robots.txt keeps no one from it (2026-12-24). It gives a job once for each of its places, under one code:
the 74 boards read that day had 2,441 rows for 1,892 jobs.
"""

from __future__ import annotations

from jobbot_engine.model import Listing, SourceKind
from jobbot_engine.sources.base import Detail, Json, answer_object, every_place, objs, text, timestamp
from jobbot_engine.sources.html import strip
from jobbot_engine.sources.http import Http, SourceError

API = "https://apply.workable.com/api/v1/widget/accounts"
PAGES = "https://apply.workable.com"
# Every place of a job carries its whole description again: Bask Health's 259 jobs were 5 MB on 2026-12-24.
BOARD_CAP = 32 * 1024 * 1024


class Workable:
    kind: SourceKind = "workable"

    def openings(self, org: str, company: str, http: Http) -> list[Listing]:
        what = f"{company}'s Workable board"
        url = f"{API}/{org}"
        data = answer_object(http.get_json(url, {"details": "true"}, what=what, cap=BOARD_CAP), what)
        if not isinstance(data.get("jobs"), list):  # not the same as a board with no jobs
            raise SourceError(f"{what} answered in a shape it doesn't usually have")
        jobs: dict[str, list[Json]] = {}  # each job's rows, one for each place, by its code
        for row in objs(data["jobs"]):
            if code := text(row.get("shortcode")):
                jobs.setdefault(code, []).append(row)
        if data["jobs"] and not jobs:  # taken for an empty board, it would close every job it had
            raise SourceError(f"{what} answered in a shape it doesn't usually have")
        return [_listing(org, company, code, rows) for code, rows in jobs.items()]

    def detail(self, listing: Listing, http: Http) -> Detail:
        return Detail(
            description=listing.description or "",
            apply_url=f"{listing.url}/apply",
            posted_at=listing.posted_at,
            deadline=None,
            location=None,
        )


def _listing(org: str, company: str, code: str, rows: list[Json]) -> Listing:
    job = rows[0]
    places = [place for row in rows for place in _places(row)]
    if any(row.get("telecommuting") is True for row in rows):
        places.insert(0, "Remote")  # first, since only the first places fit (every_place)
    return Listing(
        source_id=f"workable:{org}",
        kind="workable",
        org=org,
        external_id=code,
        company=company,
        title=text(job.get("title")),
        location=every_place(places),
        # The feed's own link leaves the company out; the lists' links have it, as the job's page does.
        url=f"{PAGES}/{org}/j/{code}",
        posted_at=timestamp(job.get("published_on")) or timestamp(job.get("created_at")),
        description=strip(text(job.get("description"))),
    )


def _places(row: Json) -> list[str]:
    """The row's places as "Boston, Massachusetts, United States", a name that repeats given once
    ("Singapore"). One the company keeps off its page is its country alone."""
    return [
        _joined([place.get("country")])
        if place.get("hidden") is True
        else _joined([place.get("city"), place.get("region"), place.get("country")])
        for place in objs(row.get("locations"))
    ] or [_joined([row.get("city"), row.get("state"), row.get("country")])]


def _joined(names: list[object]) -> str:
    return ", ".join(dict.fromkeys(name for name in map(text, names) if name))
