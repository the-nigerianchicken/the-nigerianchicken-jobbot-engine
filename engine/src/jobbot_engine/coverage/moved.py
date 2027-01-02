"""Where a board that stopped working went.

A board that has failed for more than a day has usually moved: Carbon Robotics left Greenhouse for Ashby,
Netflix left Workday for a site of its own. For each one, this says which source jobbot already reads the
company from, or which board Greenhouse, Lever or Ashby hosts under the company's name now, so the person can
switch to it in place of only removing the old one. A board with nowhere to go is left out, and stays one to
remove. Lookups are shared with the misses' (remembered for a day) and held to `budget` a comparison.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from jobbot_engine.coverage.misses import look_up, nowhere, remembered
from jobbot_engine.model import parse_stamp
from jobbot_engine.names import key
from jobbot_engine.scheduler.decide import users_by_source
from jobbot_engine.sources.detect import board_url
from jobbot_engine.sources.http import Waits
from jobbot_engine.store.db import Store

FAILING_FOR = timedelta(days=1)  # when the screens start asking him about a board


def moved(
    config: Mapping[str, Any], store: Store, http: Any, now: datetime, budget: int = 5
) -> list[dict[str, Any]]:
    """For each board failing for more than a day: the source covering its company, or where it moved.

    Only boards someone reads count, broken or covering: a removed board keeps the state it was removed in.
    """
    read = users_by_source(config)
    sources = [s for s in config["sources"] if s["kind"] != "github_list" and s["id"] in read]
    # By lower case: a board's id is the same whatever its letter case.
    working = {s["id"].lower(): s for s in sources if s["failing_since"] is None}
    found: list[dict[str, Any]] = []
    for gone in sources:
        since = parse_stamp(gone["failing_since"])
        if since is None or now - since <= FAILING_FOR:
            continue
        covering = next(
            (s["id"] for s in working.values() if key(s["company"]) == key(gone["company"])), None
        )
        if covering is not None:
            found.append({"source_id": gone["id"], "covered_by": covering, "to": None})
            continue
        known = remembered(store, gone["company"], now)
        if known is None:
            if budget <= 0:
                continue  # the next comparison looks
            budget -= 1
            try:
                known = [look_up(store, http, gone["company"], now)]
            except Waits:  # a host asked us to slow down, or the run's time ran out
                continue
        board = known[0]
        if board is None or f"{board[0]}:{board[1]}".lower() == gone["id"].lower():
            continue
        kind, org = board
        source_id = f"{kind}:{org}"
        if source_id.lower() in working:
            covered_by = working[source_id.lower()]["id"]
            found.append({"source_id": gone["id"], "covered_by": covered_by, "to": None})
        else:
            url = board_url(kind, org, gone["url"])
            found.append(
                {"source_id": gone["id"], "covered_by": None, "to": {"kind": kind, "org": org, "url": url}}
            )
    return found


GONE = "answered 404"  # what http.NotThere says: nothing at the board's address
MOST_AT_ONCE = 5  # more of one kind at once looks like the host's fault, not the companies'
MOST_IN_A_REPORT = 200  # the coverage report's limit: the rest are dropped by the next comparison
AT_ONCE = timedelta(hours=6)  # boards that began failing this close together died at once
_NAMES = {
    "greenhouse": "Greenhouse",
    "lever": "Lever",
    "ashby": "Ashby",
    "workable": "Workable",
    "workday": "Workday",
}


def dead(
    config: Mapping[str, Any], store: Store, found: list[dict[str, Any]], now: datetime
) -> tuple[list[dict[str, Any]], list[str]]:
    """The boards to drop from each person's sources, and what held any back.

    A board that has answered 404 for more than a day doesn't exist, and asking him to remove it asks for
    the only thing he could do. It's dropped for each person who reads a working board of the same company
    (`covered_by`), or for everyone when Greenhouse, Lever and Ashby have no board under the company's name.
    One whose company moved somewhere stays, to switch: a board found by name may be another company's.
    A board not looked up yet waits for the comparison that looks.
    """
    read = users_by_source(config)
    sources = {s["id"]: s for s in config["sources"] if s["kind"] != "github_list" and s["id"] in read}
    moving = {m["source_id"]: m for m in found}
    drops: list[dict[str, Any]] = []
    for gone in sources.values():
        since = parse_stamp(gone["failing_since"])
        error = _error(store, gone)
        if since is None or now - since <= FAILING_FOR or error is None or GONE not in error:
            continue
        where = moving.get(gone["id"])
        if where is not None and where["to"] is not None:
            continue
        gone_everywhere = where is None and nowhere(store, gone["company"], now)
        for person in read[gone["id"]]:
            covering = next(
                (
                    use["source_id"]
                    for use in person["sources"]
                    if not use["paused"]
                    and use["source_id"] != gone["id"]
                    and use["source_id"] in sources
                    and sources[use["source_id"]]["failing_since"] is None
                    and key(sources[use["source_id"]]["company"]) == key(gone["company"])
                ),
                None,
            )
            if covering is not None or gone_everywhere:
                drops.append(
                    {
                        "source_id": gone["id"],
                        "user_id": person["user_id"],
                        "covered_by": covering,
                        "error": error[:500],
                    }
                )
    held: list[str] = []
    for kind in sorted({sources[d["source_id"]]["kind"] for d in drops}):
        started = {
            d["source_id"]: parse_stamp(sources[d["source_id"]]["failing_since"])
            for d in drops
            if sources[d["source_id"]]["kind"] == kind
        }
        # Boards that began failing within hours of each other died at once.
        together = {
            source_id
            for source_id, since in started.items()
            if sum(1 for other in started.values() if since and other and abs(other - since) <= AT_ONCE)
            > MOST_AT_ONCE
        }
        if together:
            name = _NAMES.get(kind, kind.title())
            held.append(
                f"{len(together)} {name} boards answered 404 at once, so none was removed: "
                f"it looks like {name}'s fault"
            )
            drops = [d for d in drops if d["source_id"] not in together]
    return drops[:MOST_IN_A_REPORT], held


def _error(store: Store, source: Mapping[str, Any]) -> str | None:
    """What the board answered last: the engine's own last check, or else what the app was told."""
    state = store.source_state(source["id"])
    if state is not None:  # the config was fetched before this run read the board, so this is newer
        return state.last_error if state.consecutive_failures > 0 else None
    error: str | None = source.get("last_error")
    return error
