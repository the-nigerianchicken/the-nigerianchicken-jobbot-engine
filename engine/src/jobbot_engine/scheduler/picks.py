"""Company boards picked for each person, from the jobs the boards had that the person's rules keep.

Once a week for each person, every company board is judged on the different jobs it had in the past 30
days (the postings stored and those everyone's Kind of job skipped), by the person's job types, companies,
ruled-out words, roles and places, the rules that say what kind of job it is. Terms, sponsorship, age and
repeats are left out: they're about one posting, not about what a board offers. The boards with the most
matching jobs, at least LEAST, are added for them, up to TOP picked boards in all. A board they removed is
never added again, and LinkedIn, Job Bank and the GitHub lists aren't boards to pick.

A picked board with no matching job for STALE is taken off again, unless the person follows its company. A
board they added themselves is never taken off. With the setting off, every board picked for them is taken
off at once.

On 2026-12-15, with production's postings, this added 40 boards and about 200 matching jobs a month for a
software intern in the US, and 37 boards and about 110 for an entry-level finance graduate in Canada.

Judging a month of every board's jobs takes about 20 s on a laptop, so it's done in the time a run has left,
the boards with the most open postings first, and a person whose boards weren't all judged carries on in the
next run.
The time is checked inside a board too: a big board judged past it held the run past its stop, and a run
stopped there kept nothing, so the next started on the same board again. One person a run.

Someone never picked for (a new account) has nothing to see until their boards are picked, so they come
before anyone else, at the start of the run's other work (scheduler/run.py), and the boards found so far are
sent after each run, EARLY at most in all: the first arrive in the run after they set up, the rest once
they're all judged.
"""

from __future__ import annotations

import copy
import json
import re
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from jobbot_engine.model import Posting, parse_stamp, stamp
from jobbot_engine.names import follows_any
from jobbot_engine.rules import Context, evaluate
from jobbot_engine.store.db import Store

TOP = 40
LEAST = 2
WINDOW = timedelta(days=30)
STALE = timedelta(days=60)
EVERY = timedelta(days=7)
# How long a drop sent when the person turned picks off is left to reach the app before it's sent again.
OFF_AGAIN = timedelta(hours=1)
NOT_BOARDS = frozenset({"linkedin", "jobbank", "github_list"})
# The rules that say what kind of job it is, judged apart from where it is, which takes most of the time
# and is the same for many jobs.
_WHAT = ("kind", "companies", "ruled_out", "roles")
_WHERE = ("places",)
_DONE = "picked:"  # meta: when the person's boards were last picked
_OFF = "picks off:"  # meta: when every pick was dropped for a person who turned picks off
_SO_FAR = "picking:"  # meta: a person's boards judged so far and their counts, while they're judged
CHECK_EVERY = 100  # jobs judged between looks at the time inside a board
# Boards added from those judged so far, the biggest first, not the best: the rest of the TOP places are left
# to the whole count.
EARLY = 10
_REMOTE = re.compile(r"\bremote\b", re.IGNORECASE)
Judge = Callable[[str, str, str], bool]


def pick(
    config: Mapping[str, Any], store: Store, now: datetime, until: float, newcomers: bool = False
) -> list[dict[str, Any]]:
    """The board-picks records to send: drops for anyone who turned picks off, and the picks of the person
    whose turn it is, unless judging their boards runs past `until` (time.monotonic()); then, for someone
    never picked for, the boards found so far. With `newcomers`, only someone never picked for."""
    records = [] if newcomers else [r for user in config["users"] if (r := _turned_off(user, store, now))]
    user = _next(config, store, now)
    if user is None or (newcomers and not _new(user, store)):
        return records
    counts, judged = _count(user, config, store, now, until)
    if counts is not None:
        store.set_meta(_DONE + user["user_id"], stamp(now) or "")
        record = _record(user, config, counts, now)
    elif judged and _new(user, store) and not store.outbox_seqs("picks"):
        # Not while earlier picks wait to be sent: the next run's config wouldn't have them, and more would go
        record = _record(user, config, _so_far(user, store), now, early=True)
    else:
        record = None
    if record is not None:
        records.append(record)
    return records


def _new(user: Mapping[str, Any], store: Store) -> bool:
    """Never picked for, or picking turned on again."""
    return not store.get_meta(_DONE + user["user_id"])


def _so_far(user: Mapping[str, Any], store: Store) -> dict[str, int]:
    return json.loads(store.get_meta(_SO_FAR + user["user_id"]) or "{}").get("counts", {})


def on(user: Mapping[str, Any]) -> bool:
    return bool(user["settings"].get("auto_boards", True))


def _live(user: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The boards picked for the person that they still use."""
    own = {use["source_id"] for use in user["sources"]}
    return [p for p in user.get("board_picks", []) if not p["refused"] and p["source_id"] in own]


def _turned_off(user: Mapping[str, Any], store: Store, now: datetime) -> dict[str, Any] | None:
    if on(user):
        return None
    store.set_meta(_DONE + user["user_id"], "")  # turned on again, they're picked for at once
    live = _live(user)
    sent = parse_stamp(store.get_meta(_OFF + user["user_id"]) or None)
    if not live or (sent is not None and now - sent < OFF_AGAIN):
        return None
    store.set_meta(_OFF + user["user_id"], stamp(now) or "")
    drop = [p["source_id"] for p in live][:100]
    return {"user_id": user["user_id"], "add": [], "matched": [], "drop": drop}


def _next(config: Mapping[str, Any], store: Store, now: datetime) -> dict[str, Any] | None:
    """Someone never picked for, the person being judged, or whose picks are the longest due."""
    users = [user for user in config["users"] if on(user)]
    for user in users:
        if _new(user, store):
            return dict(user)
    for user in users:
        if store.get_meta(_SO_FAR + user["user_id"]):
            return dict(user)
    due: list[tuple[str, str, dict[str, Any]]] = []
    for user in users:
        last = store.get_meta(_DONE + user["user_id"]) or ""
        when = parse_stamp(last or None)
        if when is None or now - when >= EVERY:
            due.append((last, user["user_id"], user))
    return min(due, key=lambda d: d[:2])[2] if due else None


def _count(
    user: Mapping[str, Any], config: Mapping[str, Any], store: Store, now: datetime, until: float
) -> tuple[dict[str, int] | None, int]:
    """How many matching jobs each board had, or None if the time ran out first (carried on next run); and
    how many boards this call judged."""
    key = _SO_FAR + user["user_id"]
    going: dict[str, Any] = json.loads(store.get_meta(key) or "{}")
    version = user["settings"]["version"]
    if going.get("version") != version:
        going = {"version": version, "judged": [], "counts": {}}
    counts: dict[str, int] = going["counts"]
    judged = set(going["judged"])
    since = now - WINDOW
    sizes = store.open_counts()
    boards = sorted(
        (s["id"] for s in config["sources"] if s["kind"] not in NOT_BOARDS and s["id"] not in judged),
        key=lambda source_id: (-sizes.get(source_id, 0), source_id),
    )
    judge = judge_of(user["settings"], now)
    done = 0
    for source_id in boards:
        if time.monotonic() >= until:
            store.set_meta(key, json.dumps(going))
            return None, done
        matches = _board_matches(source_id, store, since, judge, until)
        if matches is None:  # out of time inside the board: it's judged whole next run
            store.set_meta(key, json.dumps(going))
            return None, done
        if matches:
            counts[source_id] = matches
        going["judged"].append(source_id)
        done += 1
    store.set_meta(key, "")
    return counts, done


def _board_matches(source_id: str, store: Store, since: datetime, judge: Judge, until: float) -> int | None:
    """The board's jobs the person's rules keep, or None if the time ran out before they were all judged."""
    matches = 0
    for n, (company, title, place) in enumerate(store.board_jobs(source_id, since), start=1):
        matches += judge(company, title, place)
        if n % CHECK_EVERY == 0 and time.monotonic() >= until:
            return None
    return matches


def _only(settings: Mapping[str, Any], kept: tuple[str, ...]) -> dict[str, Any]:
    doc = copy.deepcopy(dict(settings))
    for rule_id, rule in doc["rules"].items():
        rule["on"] = rule["on"] and rule_id in kept
    return doc


def judge_of(settings: Mapping[str, Any], now: datetime) -> Judge:
    """Whether the person's rules keep a job, by its company, title and location. What it is and where it
    is are judged apart, each remembered, since a month of jobs has far fewer of either."""
    what_rules, where_rules = _only(settings, _WHAT), _only(settings, _WHERE)
    context = Context(now=now, details=settings["details"], follows=())
    what: dict[tuple[str, str], bool] = {}
    where: dict[str, bool] = {}

    def kept(rules: Mapping[str, Any], company: str, title: str, place: str) -> bool:
        probe = Posting(
            id="0" * 16, source_id="greenhouse:probe", external_id="", company=company, title=title,
            location=place, url="", apply_url="", posted_at=None, deadline=None,
            remote=bool(_REMOTE.search(place)), terms=(), description="", first_seen_at=now, closed_at=None,
            content_hash="",
        )  # fmt: skip
        return evaluate(probe, rules, context).state == "new"

    def judge(company: str, title: str, place: str) -> bool:
        if (company, title) not in what:
            what[company, title] = kept(what_rules, company, title, "")
        if not what[company, title]:
            return False
        if place not in where:
            where[place] = kept(where_rules, "", "", place)
        return where[place]

    return judge


def _record(
    user: Mapping[str, Any],
    config: Mapping[str, Any],
    counts: Mapping[str, int],
    now: datetime,
    early: bool = False,
) -> dict[str, Any] | None:
    """What to add, mark matched and drop; `early`, from boards judged so far: only what to add."""
    own = {use["source_id"] for use in user["sources"]}
    refused = {p["source_id"] for p in user.get("board_picks", []) if p["refused"]}
    live = _live(user)
    ranked = sorted(
        (s for s, n in counts.items() if n >= LEAST and s not in own and s not in refused),
        key=lambda s: (-counts[s], s),
    )
    add = [{"source_id": s, "matches": counts[s]} for s in ranked[: max(0, TOP - len(live))]]
    matched = [
        {"source_id": p["source_id"], "matches": counts[p["source_id"]]}
        for p in live
        if counts.get(p["source_id"])
    ]
    sources = {s["id"]: s for s in config["sources"]}
    followed = tuple(follow["company"] for follow in user["follows"])
    drop = [
        p["source_id"]
        for p in live
        if not counts.get(p["source_id"])
        and now - (parse_stamp(p["matched_at"]) or now) > STALE
        and not _followed(sources.get(p["source_id"]), followed)
    ]
    if early:
        add, matched, drop = add[: max(0, EARLY - len(live))], [], []
    if not add and not matched and not drop:
        return None
    return {"user_id": user["user_id"], "add": add[:100], "matched": matched[:100], "drop": drop[:100]}


def _followed(source: Mapping[str, Any] | None, followed: tuple[str, ...]) -> bool:
    return source is not None and follows_any(followed, source["company"], source["org"])
