"""Which sources a run checks: followed companies' boards and GitHub lists every 5 minutes, the rest hourly.

Until 2026-12-20 each person chose how often each of their sources was checked (5, 15, 60 or 1440 minutes),
and a board was read for everyone at the keenest one's. Nobody chose 15 or a day; following is how a company
is watched closely. So it became one rule, and a use's stored frequency_minutes isn't read any more.

A source isn't checked whenever its interval has passed since the last check, or every hourly source would
come due in the same run, as they all did on the first day. Each has its own moments instead: every
`interval` minutes, starting at an offset taken from a hash of its id, rounded to the 5-minute runs. So an
hourly source is due in one run of the hour's twelve, the same one each hour, and each run reads about a
twelfth of them. A run that was missed is made up by the next, since a source is due once one of its moments
has passed since its last check.

A source never checked is due at once, but a run takes at most NEW_PER_RUN of them, those checked most often
first, so a single added source is read in the next run and a launch-day import of thousands is spread over
the first hour or so. After the server was down, every source is due at once; a run then takes at most
OVERDUE_PER_RUN of them, those waiting longest first, and the rest in the runs after. Followed sources are
never held back.

A source whose host turned its last try away (a 429) is never marked checked, so it would stay the longest
waiting and take those places every run: from 2026-11-15 Workday's ~380 boards did, and hourly boards that
answer waited hours. Until it's read again, it waits behind the sources that answer, and gets the places left.

Workday's boards are all asked at one host (sources/workday.py), so a run takes at most WORKDAY_PER_RUN of
those not followed, the longest waiting first. On 2026-11-22 a run that caught up ~350 of them at once was
followed within the hour by Workday turning the server away for 8 days.

A company board nobody uses (Greenhouse, Lever, Ashby) is still read once a day, with no one to judge its jobs
for, so what it has is known when boards are picked for people (scheduler/picks.py). Workday's aren't: they're
searched for what their people want, and Workday turns the server away when asked too much. Boards nobody
uses wait behind the ones people use: a day since their last read is longer than any hourly board waits.

A searched source (LinkedIn, Job Bank) is one source holding every job, so it's never held back either: on
2026-11-24 LinkedIn turned one run away, then waited behind ~570 refused Workday boards that always waited
longer, and wasn't read for six days.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from jobbot_engine.model import SourceKind, parse_stamp, stamp
from jobbot_engine.names import follows
from jobbot_engine.store.db import Store

FOLLOWED_MINUTES = 5
USED_MINUTES = 60  # every source someone uses that isn't followed or a GitHub list
# Read every run like a followed board: two sources for everyone, cheap, the yardstick of missed and speed.
EVERY_RUN_KINDS: frozenset[SourceKind] = frozenset({"github_list"})
RUN_MINUTES = 5  # how often the server's timer starts a run
NEW_PER_RUN = 150
# Twice an ordinary run's share of 2,250 hourly sources: never reached unless runs were missed.
OVERDUE_PER_RUN = 400
# About 50 Workday boards are due in an ordinary run (~600 hourly, over 12 runs); this catches a backlog up
# in about two hours without asking Workday for hundreds of boards at once.
WORKDAY_PER_RUN = 80
# A source checked this recently is never due, whatever its interval: it absorbs the timer's jitter.
JITTER = timedelta(minutes=4)
# One source each, holding every job and only searched: never held back.
SEARCHED_KINDS: frozenset[SourceKind] = frozenset({"jobbank", "linkedin"})
# Boards read whole in one request, read daily when nobody uses them.
SURVEYED_KINDS: frozenset[SourceKind] = frozenset({"greenhouse", "lever", "ashby"})
SURVEY_MINUTES = 1440
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
_TURNED_AWAY = "turned away:"


def intervals(config: Mapping[str, Any]) -> dict[str, int]:
    """Each source someone uses and doesn't pause: every 5 minutes if anyone using it follows its company, or
    it's a GitHub list; hourly otherwise. A use's stored frequency_minutes is no longer read."""
    sources = {source["id"]: source for source in config["sources"]}
    every: dict[str, int] = {}
    for user in config["users"]:
        followed = [follow["company"] for follow in user["follows"]]
        for use in user["sources"]:
            source = sources.get(use["source_id"])
            if source is None or use["paused"]:
                continue
            minutes = USED_MINUTES
            if source["kind"] in EVERY_RUN_KINDS or any(
                follows(company, source["company"], source["org"]) for company in followed
            ):
                minutes = FOLLOWED_MINUTES
            every[source["id"]] = min(minutes, every.get(source["id"], minutes))
    return every


def surveyed(config: Mapping[str, Any]) -> dict[str, int]:
    """The boards nobody uses that are read anyway, each once a day."""
    used = {use["source_id"] for user in config["users"] for use in user["sources"]}
    return {
        source["id"]: SURVEY_MINUTES
        for source in config["sources"]
        if source["kind"] in SURVEYED_KINDS and source["id"] not in used
    }


def offset(source_id: str, minutes: int) -> int:
    """Where in each of its intervals a source's moment falls, in minutes: stable, and on a run's minute."""
    if minutes <= RUN_MINUTES:
        return 0
    spread = int(hashlib.sha256(source_id.encode()).hexdigest()[:8], 16) % minutes
    return spread - spread % RUN_MINUTES


def last_moment(source_id: str, minutes: int, now: datetime) -> datetime:
    """The latest of the source's moments at or before `now`."""
    since = (now - _EPOCH) // timedelta(minutes=1)
    start = offset(source_id, minutes)
    return _EPOCH + timedelta(minutes=start + (since - start) // minutes * minutes)


def mark_turned_away(store: Store, source_id: str, now: datetime) -> None:
    """The source's host turned this run's try away: it waits behind the others until it's read again."""
    store.set_meta(_TURNED_AWAY + source_id, stamp(now) or "")


def turned_away_at(store: Store, source_id: str) -> datetime | None:
    return parse_stamp(store.get_meta(_TURNED_AWAY + source_id) or None)


def due_sources(config: Mapping[str, Any], store: Store, now: datetime) -> list[dict[str, Any]]:
    sources = {source["id"]: source for source in config["sources"]}
    due: list[dict[str, Any]] = []
    waiting: list[tuple[bool, bool, datetime, str]] = []
    never: list[tuple[bool, bool, int, str]] = []
    unused = surveyed(config)
    every = {**unused, **intervals(config)}
    for source_id, minutes in every.items():
        state = store.source_state(source_id)
        last = state.last_checked_at if state else None
        if last is None:
            never.append(
                (source_id in unused, turned_away_at(store, source_id) is not None, minutes, source_id)
            )
        elif last < last_moment(source_id, minutes, now) and now - last >= JITTER:
            if minutes <= FOLLOWED_MINUTES or sources[source_id]["kind"] in SEARCHED_KINDS:
                due.append(sources[source_id])
            else:
                refused = turned_away_at(store, source_id)
                waiting.append((source_id in unused, refused is not None and refused > last, last, source_id))
    share = _WorkdayShare(every)
    due += share.take(sources, [source_id for *_order, source_id in sorted(waiting)], OVERDUE_PER_RUN)
    due += share.take(sources, [source_id for *_order, source_id in sorted(never)], NEW_PER_RUN)
    return due


class _WorkdayShare:
    """WORKDAY_PER_RUN places for Workday boards not followed, shared by the overdue and the new."""

    def __init__(self, minutes: Mapping[str, int]) -> None:
        self.minutes = minutes
        self.left = WORKDAY_PER_RUN

    def take(
        self, sources: Mapping[str, dict[str, Any]], ordered: list[str], places: int
    ) -> list[dict[str, Any]]:
        """The first `places` of `ordered`, passing over unfollowed Workday boards past their share."""
        taken: list[dict[str, Any]] = []
        for source_id in ordered:
            if len(taken) == places:
                break
            source = sources[source_id]
            if source["kind"] == "workday" and self.minutes[source_id] > FOLLOWED_MINUTES:
                if self.left == 0:
                    continue
                self.left -= 1
            taken.append(source)
        return taken
