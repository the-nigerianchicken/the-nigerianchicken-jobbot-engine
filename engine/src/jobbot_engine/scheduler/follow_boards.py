"""Boards for the companies people follow.

Following a company reads the boards the app knows it by, at once (app/src/api/app/sources.ts). This is the
rest: a company nobody has a board for is looked up on Greenhouse, Lever and Ashby, PER_RUN companies a run,
and one with no answer again after AGAIN, since companies do open boards. A board that turned up since, or
that someone followed before the app did this, is read for them too. One they removed is never added back, nor
is one that's failing: a dead board is taken off everyone after a day (coverage/moved.py), and adding it again
would go round all day. A company whose only boards fail is looked up, since it has usually moved.

Workable is asked the first time a company is looked up, and again only until it has answered: the
companies looked up before jobbot could read it would otherwise all get their boards at once, and each new
one costs database writes.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from jobbot_engine.model import SourceKind, stamp
from jobbot_engine.names import EVERYONES, bare_key, is_board_of, key
from jobbot_engine.sources.detect import board_url
from jobbot_engine.sources.find_board import find_named, on_workable_board
from jobbot_engine.sources.http import OutOfTime, Waits
from jobbot_engine.store.db import Store

PER_RUN = 2  # companies looked up: up to fifteen requests each, most answered in well under a second
AGAIN = timedelta(days=7)
MINUTES = 60  # as Sources adds a board; a followed one is read every 5 minutes whatever this says
MOST = 50  # sources and uses a sources-add holds: the rest go next run
_LOOKED = "follow looked:"
_WORKABLE_UNANSWERED = "follow workable unanswered:"
log = logging.getLogger(__name__)


def _looked(store: Store, company: str, now: datetime) -> bool:
    """Whether the company was looked up lately."""
    at = store.get_meta(_LOOKED + key(company))
    return at is not None and now - datetime.fromisoformat(at) < AGAIN


class _Catalogue:
    """The catalogue's boards by every way a follow can name one, so each follow isn't compared with each."""

    def __init__(self, sources: list[dict[str, Any]]) -> None:
        self.by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for source in sources:
            if source["kind"] in EVERYONES:
                continue
            account = key(source["org"].split("|")[0])
            for name in {account, key(source["company"]), bare_key(source["company"])}:
                self.by_key[name].append(source)

    def of(self, follow: str) -> list[str]:
        near = [s for name in {key(follow), bare_key(follow)} for s in self.by_key.get(name, [])]
        return sorted({s["id"] for s in near if is_board_of(follow, s["id"], s["company"])})


def _workable(company: str, store: Store, http: Any) -> tuple[SourceKind, str, str] | None:
    """The company's Workable board, the first time it's looked up or while Workable hasn't answered. Workable
    failing waits for the company's next lookup, and holds up no other company's."""
    unanswered = _WORKABLE_UNANSWERED + key(company)
    if store.get_meta(_LOOKED + key(company)) is not None and store.get_meta(unanswered) != "yes":
        return None
    try:
        found = on_workable_board(company, http)
    except OutOfTime:
        raise
    except Exception as error:
        log.warning("Workable couldn't be asked for a followed company's board: %s", type(error).__name__)
        store.set_meta(unanswered, "yes")
        return None
    if store.get_meta(unanswered) is not None:
        store.set_meta(unanswered, "no")
    return found


def boards_for_follows(
    config: Mapping[str, Any], store: Store, http: Any, now: datetime, until: float
) -> dict[str, Any] | None:
    """A sources-add of the boards people follow a company for and don't read; None when there are none."""
    catalogue = _Catalogue(config["sources"])
    failing = {source["id"] for source in config["sources"] if source["failing_since"] is not None}
    uses: dict[tuple[str, str], dict[str, Any]] = {}
    wanting: dict[str, tuple[str, list[str]]] = {}  # by company: its name, and who follows it

    def read(user_id: str, source_id: str) -> None:
        use = {"user_id": user_id, "source_id": source_id, "frequency_minutes": MINUTES, "paused": False}
        uses.setdefault((user_id, source_id), use)

    for user in config["users"]:
        reads = {use["source_id"] for use in user["sources"]}
        refused = {pick["source_id"] for pick in user.get("board_picks", []) if pick["refused"]}
        for follow in user["follows"]:
            company = follow["company"]
            boards = catalogue.of(company)
            if not key(company) or not reads.isdisjoint([*boards, follow.get("source_id")]):
                continue
            working = [source_id for source_id in boards if source_id not in failing]
            if working:
                for source_id in working:
                    if source_id not in refused:
                        read(user["user_id"], source_id)
            else:
                wanting.setdefault(key(company), (company, []))[1].append(user["user_id"])

    sources: dict[str, dict[str, Any]] = {}
    known = {source["id"].lower(): source["id"] for source in config["sources"]}
    asked = 0
    for company, people in wanting.values():
        if asked >= PER_RUN or time.monotonic() >= until:
            break
        if _looked(store, company, now):
            continue
        asked += 1
        try:
            found = find_named(company, http) or _workable(company, store, http)
        except Waits:  # a host asked us to slow down, or the run's time ran out: a later run looks
            break
        except Exception as error:  # one company failing never stops the rest; it isn't asked again every run
            # Its kind only: a log never names a company someone follows, and an error's text has its address.
            log.warning("a followed company's board couldn't be looked up: %s", type(error).__name__)
            found = None
        store.set_meta(_LOOKED + key(company), now.isoformat())
        if found is None:
            continue
        kind, org, name = found
        source_id = known.get(f"{kind}:{org}".lower(), f"{kind}:{org}")
        if source_id not in known.values():
            sources[source_id] = {
                "id": source_id,
                "kind": kind,
                "org": org,
                "company": name,
                "url": board_url(kind, org, ""),
                "added_at": stamp(now),
                "added_by": "person",
                "status": "unknown",
                "failing_since": None,
                "last_error": None,
            }
        for user_id in people:
            read(user_id, source_id)
    if not uses:
        return None
    # A board looked up goes first: it's asked for again only after AGAIN.
    ordered = sorted(uses.values(), key=lambda use: use["source_id"] not in sources)
    return {"sources": list(sources.values()), "user_sources": ordered[:MOST]}
