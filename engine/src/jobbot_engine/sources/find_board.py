"""Finding a followed company's board when nobody has linked to it.

A company someone follows can be missing from every list: on 2026-09-24, 39 of 81 followed companies were.
This asks Greenhouse, Lever and Ashby directly whether they host a board under the company's name, and
Workable for a company just followed.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable
from typing import Any

from jobbot_engine.model import SourceKind
from jobbot_engine.names import same_company
from jobbot_engine.sources.base import items, obj, text
from jobbot_engine.sources.http import HostResting, Http, NotThere, OutOfTime, SourceError, TurnedAway, Waits
from jobbot_engine.sources.workable import API as WORKABLE


def slugs(name: str) -> list[str]:
    """The shapes a company's name usually takes in a board's address."""
    plain = re.sub(r"[^a-z0-9]+", "", name.lower())
    spaced = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return list(dict.fromkeys([plain, spaced, spaced.replace("-", "")]))


def _greenhouse(slug: str, http: Http) -> int:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    return len(items(obj(http.get_json(url, what=f"Greenhouse board {slug}")).get("jobs")))


def _lever(slug: str, http: Http) -> int:
    data: Any = http.get_json(
        f"https://api.lever.co/v0/postings/{slug}", {"mode": "json"}, what=f"Lever board {slug}"
    )
    return len(items(data))


def _ashby(slug: str, http: Http) -> int:
    url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
    return len(items(obj(http.get_json(url, what=f"Ashby board {slug}")).get("jobs")))


BOARDS: tuple[tuple[SourceKind, Callable[[str, Http], int]], ...] = (
    ("greenhouse", _greenhouse),
    ("lever", _lever),
    ("ashby", _ashby),
)


def find(company: str, http: Http, budget: int = 9) -> tuple[SourceKind, str, int] | None:
    """(kind, org, how many jobs) for the first board with jobs, asking at most `budget` times."""
    return search(company, http, budget)[0]


def search(company: str, http: Http, budget: int = 9) -> tuple[tuple[SourceKind, str, int] | None, bool]:
    """find's answer, and whether there's surely no board: every place it could be was asked and answered
    404. A board with no jobs, an odd answer or one that failed some other way might be the company's."""
    asked = 0
    absent = True
    unanswered: Waits | None = None
    for slug, (kind, count) in itertools.product(slugs(company), BOARDS):
        if asked >= budget:
            absent = False
            break
        asked += 1
        try:
            jobs = count(slug, http)
        except OutOfTime:
            raise
        except Waits as error:
            unanswered = error
            continue
        except TurnedAway:
            unanswered = HostResting(f"a board host turned the lookup for {company} away")
            continue
        except NotThere:
            continue
        except SourceError:
            absent = False
            continue
        if jobs:
            return (kind, slug, jobs), False
        absent = False
    if unanswered is not None:  # not "no board": one of the places it could be didn't answer
        raise unanswered
    return None, absent


# What companies add to their name in a board's address: grafanalabs, scaleai.
ADDED = ("labs", "ai", "hq")


def find_named(company: str, http: Http) -> tuple[SourceKind, str, str] | None:
    """(kind, org, the company's name there) for a followed company: `find`'s board, or a Greenhouse one whose
    address adds an ending, taken only when the board says it's this company's. Lever and Ashby don't say
    whose a board is, so they're asked for the name alone."""
    hit, _ = search(company, http)
    if hit is not None:
        return hit[0], hit[1], company
    plain = slugs(company)[0]
    for slug in (plain + added for added in ADDED if plain and not plain.endswith(added)):
        try:
            if not _greenhouse(slug, http):
                continue
            url = f"https://boards-api.greenhouse.io/v1/boards/{slug}"
            name = str(obj(http.get_json(url, what=f"Greenhouse board {slug}")).get("name") or "").strip()
        except (OutOfTime, Waits):
            raise
        except SourceError:
            continue
        if same_company(company, name):
            return "greenhouse", slug, name
    return None


def on_workable_board(company: str, http: Http) -> tuple[SourceKind, str, str] | None:
    """(kind, org, the company's name there) of a followed company's Workable board, taken only when it has
    jobs and says it's this company's. Raises when Workable doesn't say: that isn't "no board"."""
    for slug in slugs(company):
        try:
            board = obj(http.get_json(f"{WORKABLE}/{slug}", what=f"Workable board {slug}"))
        except NotThere:
            continue
        name = text(board.get("name"))
        if items(board.get("jobs")) and same_company(company, name):
            return "workable", slug, name
    return None
