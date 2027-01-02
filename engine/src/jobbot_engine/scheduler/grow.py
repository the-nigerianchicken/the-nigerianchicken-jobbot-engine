"""The shared catalogue of company boards, grown by the boards employers link to.

A LinkedIn or Job Bank posting often sends people to the employer's own board (describe.boards_in). Such a
board jobbot doesn't know yet is added to the catalogue, used by no one: once its jobs are read
(due.surveyed), picking boards for people (scheduler/picks.py) can choose it for whoever its jobs suit. It's
added as a board found through a posting (added_by "missed_posting"), as coverage adds the boards the GitHub
lists point at.

Each sources-add makes the app build every engine's config again, which reads every source and use in D1, so
the boards found are held in the store and sent together, at most every EVERY.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from jobbot_engine.model import SourceKind, parse_stamp, stamp
from jobbot_engine.sources.detect import board_url
from jobbot_engine.store.db import Store

MOST = 50  # sources a sources-add holds: the rest are found again by a later run
EVERY = timedelta(hours=6)
HOLD = 500  # boards held between sends at most: the rest are found again by a later run
_HELD = "grow:held"
_SENT = "grow:sent_at"

Board = tuple[SourceKind, str, str]


def held(store: Store, found: Iterable[Board], now: datetime) -> list[Board] | None:
    """The boards to send now, found this run and held from earlier ones; None while they wait for EVERY to
    pass since the last send."""
    boards: list[Board] = [(kind, org, name) for kind, org, name in json.loads(store.get_meta(_HELD) or "[]")]
    for board in found:
        if board not in boards and len(boards) < HOLD:
            boards.append(board)
    sent = parse_stamp(store.get_meta(_SENT) or None)
    if boards and sent is not None and now - sent < EVERY:
        store.set_meta(_HELD, json.dumps(boards))
        return None
    if boards:
        store.set_meta(_HELD, "[]")
        store.set_meta(_SENT, stamp(now) or "")
    return boards


def grown(
    config: Mapping[str, Any], found: Iterable[tuple[SourceKind, str, str]], now: datetime
) -> dict[str, Any] | None:
    """A sources-add of the boards in `found` ((kind, org, company)) that the catalogue hasn't got, in any
    letter case; None when there are none."""
    known = {source["id"].lower() for source in config["sources"]}
    adding: dict[str, dict[str, Any]] = {}
    for kind, org, company in found:
        source_id = f"{kind}:{org}"
        if source_id.lower() in known or source_id.lower() in adding or len(adding) >= MOST:
            continue
        adding[source_id.lower()] = {
            "id": source_id,
            "kind": kind,
            "org": org,
            "company": company,
            "url": board_url(kind, org, ""),
            "added_at": stamp(now),
            "added_by": "missed_posting",
            "status": "unknown",
            "failing_since": None,
            "last_error": None,
        }
    return {"sources": list(adding.values()), "user_sources": []} if adding else None
