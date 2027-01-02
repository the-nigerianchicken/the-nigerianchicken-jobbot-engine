"""IBM runs its own board. Its careers page asks a public search, 100 jobs at most an answer, and has ~5,000.

Its student and entry-level jobs (~300) are read whole, by the level IBM gives each. When someone wants other
jobs too, the newest of the rest are read, in the countries they want: 3,000 of IBM's jobs are in India.
A row has no description (its short one stops mid-sentence), so a new job's text is asked of the same search,
one job at a time. The job pages themselves are behind a bot check, and jobbot never asks for them.
"""

from __future__ import annotations

from dataclasses import replace

from jobbot_engine.model import Listing, SourceKind
from jobbot_engine.sources.base import (
    Detail,
    Json,
    Openings,
    Wants,
    answer_object,
    every_place,
    from_listing,
    items,
    obj,
    objs,
    text,
    timestamp,
)
from jobbot_engine.sources.html import strip
from jobbot_engine.sources.http import Http, SourceError

API = "https://www-api.ibm.com/search/api/v2"
PER_PAGE = 100  # the most the search gives at once
STUDENT_PAGES = 10
NEWEST_PAGES = 2

NUMBER = "field_text_01"
# The day IBM first posted the job. Its `dcdate` moves when a job is refreshed: one from August said December.
POSTED = "effectivedate"
COUNTRY, AREA, MODE = "field_keyword_05", "field_keyword_08", "field_keyword_17"
LEVEL, PLACE, CITIES = "field_keyword_18", "field_keyword_19", "field_keyword_21"
LABELS = (COUNTRY, AREA, MODE, LEVEL, PLACE)  # what the search writes after a job's text, in this order

_STUDENT: Json = {"terms": {LEVEL: ["Internship", "Entry Level"]}}
_ROW = ["title", "url", NUMBER, POSTED, COUNTRY, MODE, CITIES]
# The countries IBM writes another way than jobbot does (schema/data/places.json).
_IBM_NAMES = {"South Korea": "Korea, Republic of", "UAE": "United Arab Emirates"}
_OUR_NAMES = {theirs: ours for ours, theirs in _IBM_NAMES.items()}


def payload(rule: Json, fields: list[str], page: int = 0, size: int = PER_PAGE) -> Json:
    """One question to the search: the jobs that pass `rule`, the newest first."""
    return {
        "appId": "careers",
        "scopes": ["careers2"],
        "lang": "zz",
        "localeSelector": {},
        "query": {"bool": {"must": []}},
        "post_filter": rule,
        "sort": [{POSTED: "desc"}, {"_id": "desc"}],
        "from": page * PER_PAGE,
        "size": size,
        "_source": fields,
    }


def _others(countries: frozenset[str] | None) -> Json:
    """The jobs at every other level, in these countries (None: anywhere)."""
    rule: Json = {"must_not": [_STUDENT]}
    if countries is not None:
        rule["must"] = [{"terms": {COUNTRY: sorted(_IBM_NAMES.get(c, c) for c in countries)}}]
    return {"bool": rule}


def _rows(http: Http, question: Json, what: str) -> list[Json]:
    hits = obj(answer_object(http.post_json(API, question, what=what), what).get("hits"))
    if "hits" not in hits:
        raise SourceError(f"{what} answered in a shape it doesn't usually have")
    return [obj(hit.get("_source")) for hit in objs(hits["hits"])]


class Ibm:
    kind: SourceKind = "ibm"

    def openings(self, org: str, company: str, http: Http) -> Openings:
        return self._read(org, company, http, [(_STUDENT, STUDENT_PAGES)])

    def search(self, org: str, company: str, http: Http, wants: Wants) -> Openings:
        """The newest of its other jobs too, whatever the words: the rules judge each title."""
        asks = [(_STUDENT, STUDENT_PAGES), (_others(wants.countries), NEWEST_PAGES)]
        return self._read(org, company, http, asks)

    def _read(self, org: str, company: str, http: Http, asks: list[tuple[Json, int]]) -> Openings:
        what = f"{company}'s job search"
        found: dict[str, Listing] = {}
        for rule, pages in asks:
            for page in range(pages):
                rows = _rows(http, payload(rule, _ROW, page), what)
                for row in rows:
                    number = text(row.get(NUMBER))
                    if number and text(row.get("title")):
                        found.setdefault(number, _listing(org, company, number, row))
                if len(rows) < PER_PAGE:
                    break
        # Some of its jobs, not all of them: absence from it closes nothing.
        return Openings(found.values(), complete=False)

    def detail(self, listing: Listing, http: Http) -> Detail:
        what = f"{listing.company}'s job {listing.external_id}"
        text = job_text(http, int(listing.external_id), what)
        if text is None:
            raise SourceError(f"{what} isn't in its search any more")
        return replace(from_listing(listing), description=text)


def job_text(http: Http, number: int, what: str) -> str | None:
    """The text of the job with this number, or None when the search doesn't have it."""
    rows = _rows(http, payload({"term": {NUMBER: number}}, ["body", *LABELS], size=1), what)
    return _text(rows[0]) if rows else None


def _listing(org: str, company: str, number: str, row: Json) -> Listing:
    return Listing(
        source_id=f"ibm:{org}",
        kind="ibm",
        org=org,
        external_id=number,
        company=company,
        title=text(row.get("title")),
        location=_place(row),
        url=text(row.get("url")) or f"https://careers.ibm.com/careers/JobDetail?jobId={number}",
        posted_at=timestamp(row.get(POSTED)),
        description="",
    )


def _place(row: Json) -> str:
    """Each of the job's cities with its country, or the country alone when IBM gives no city."""
    theirs = text(row.get(COUNTRY))
    country = _OUR_NAMES.get(theirs, theirs)
    cities = [_city(text(name)) for name in items(row.get(CITIES))]
    where = [", ".join(part for part in (city, country) if part) for city in cities if city != "No City"]
    remote = ["Remote"] if text(row.get(MODE)) == "Remote" else []
    return every_place([*(where or [country]), *remote])


def _city(name: str) -> str:
    return name.title() if name.isupper() else name


def _text(row: Json) -> str:
    """The job's text. The search ends it with the job's own labels and IBM's skill tags, on the same line."""
    body = " ".join(strip(text(row.get("body"))).split())
    labels = " ".join(" ".join(text(row.get(name)) for name in LABELS).split())
    end = body.rfind(labels) if labels else -1
    return body[:end].rstrip() if end > 0 else body
