"""A new account's first jobs, seconds after it's set up.

A run reads what's due, picks the person's boards and judges everything on them, which takes it minutes. So
that New isn't empty until then, the app asks for a first look as a job (scheduler/jobs.py), with the person's
settings, sources and follows in it, since the engine's copy of the config doesn't have them yet.

The newest open postings jobbot already holds are judged by company, title and place, as board picks are,
which reads no record: the ones kept on the person's own sources are shown, and the boards with the most kept,
up to BOARDS, are picked for them once, with their jobs. Only those to be shown are read whole and judged by
every rule, as a run would. Nothing is written in the store: the next run judges it all as for anyone new,
Repeats included, and picks the rest of their boards.
"""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from jobbot_engine.api_client.client import ApiClient
from jobbot_engine.repeats import Copies, copy_from
from jobbot_engine.rules import Context, evaluate
from jobbot_engine.scheduler.decide import decision_record, kept_since
from jobbot_engine.scheduler.picks import LEAST, NOT_BOARDS, judge_of
from jobbot_engine.store.db import Store

WINDOW = timedelta(days=30)
NEWEST = 20_000  # postings judged at most
SHOWN = 150  # jobs sent at most
BOARDS = 20  # boards picked at most: half of a person's, the rest left to the whole count
SECONDS = 12.0  # judging stops here, with what it has, inside the 30 s a job gets
CHECK_EVERY = 100
BATCH = 100  # what one request to the app takes (schema/postings-batch.json)


def run(job: Mapping[str, Any], store: Store, api: ApiClient, now: datetime) -> dict[str, Any]:
    given = job["input"]
    settings, own = given["settings"], set(given["sources"])
    user = {"user_id": job["user_id"], "settings": settings}
    since = max(now - WINDOW, kept_since(user, now))
    judge = judge_of(settings, now)
    kept: list[tuple[str, str]] = []  # (posting, source), newest first
    row_of: dict[str, sqlite3.Row] = {}
    rows = store.newest_open(since, NEWEST)
    until = time.monotonic() + SECONDS  # from here: reading them can take the server's disk seconds
    for n, row in enumerate(rows, start=1):
        if judge(row["company"], row["title"], row["location"]):
            kept.append((row["posting_id"], row["source_id"]))
            row_of[row["posting_id"]] = row
        if n % CHECK_EVERY == 0 and time.monotonic() >= until:
            break
    picked = _boards(kept, own) if given["pick"] and settings.get("auto_boards", True) else {}
    # One copy of each job on what's theirs, told apart as a run's Repeats rule does.
    theirs = [posting for posting, source in kept if source in own or source in picked]
    shown = Copies(copy_from(row_of[posting]) for posting in theirs).once()
    show = [posting for posting, _source in kept if posting in shown][:SHOWN]
    context = Context(
        now=now,
        details=settings["details"],
        follows=tuple(given["follows"]),
        degrees=store.listed_degrees,
    )
    decisions = [
        {**decision_record(user, posting, outcome, now), "alert_reason": None}  # found before, so not news
        for posting in store.postings(show)
        if (outcome := evaluate(posting, settings, context)).state == "new"
    ]
    if picked:
        add = [{"source_id": source, "matches": count} for source, count in picked.items()]
        api.send_picks({"user_id": job["user_id"], "add": add, "matched": [], "drop": []}, waiting=True)
    for at in range(0, len(decisions), BATCH):
        batch = {"postings": [], "decisions": decisions[at : at + BATCH], "closed": []}
        api.send_postings(batch, waiting=True)
    return {"found": len(decisions)}


def _boards(kept: list[tuple[str, str]], own: set[str]) -> dict[str, int]:
    """The company boards with the most of these jobs that aren't the person's already."""
    counts = Counter(source for _posting, source in kept)
    ranked = sorted(
        (
            source
            for source, count in counts.items()
            if count >= LEAST and source not in own and source.partition(":")[0] not in NOT_BOARDS
        ),
        key=lambda source: (-counts[source], source),
    )
    return {source: counts[source] for source in ranked[:BOARDS]}
