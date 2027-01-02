"""Reading one source: what's new, what changed, what closed, and what no one collects.

A listing no one's kinds of role keep is recorded as skipped and goes no further. A GitHub-list row's short
link is first followed to the job's own link, and its job is dated by the earliest day a list gives. A row
whose job jobbot already reads on its own board is left out, since the native copy has the full description.
A new or changed listing gets its details, within the run's budget, and is stored and queued. A list row's
details are its page, read once every row is taken; one not read in time is described later (run.py). A
posting closes only after it's missing from two successful checks in a row (more where a board's searches take
turns), and one a list dropped only once its job's own site doesn't say it's open (still_open.py). A board
that suddenly answers with nothing while it had 5 or more open counts as a failure rather than closing
everything.

A board that only answers searches (Workday) is also searched for what its people want besides
internships (rules.searches), in the countries their Places choose; anyone with no place chosen has it
searched everywhere.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, TypeGuard

from jobbot_engine.model import Listing, Posting, SourceKind, listing_hash, posting_id, stamp
from jobbot_engine.names import follows_any
from jobbot_engine.places import countries_in, expand, keep_countries, names_a_country
from jobbot_engine.rules import role_words, searched_kinds, searches, skip_reason
from jobbot_engine.scheduler.due import mark_turned_away, offset
from jobbot_engine.sources import READERS, SourceError, to_posting
from jobbot_engine.sources.base import RoleSearch, Searches, Wants, from_listing
from jobbot_engine.sources.describe import PAGE_KINDS, PAGE_WAITS, Page, Read, describe_all, with_page
from jobbot_engine.sources.detect import native_id
from jobbot_engine.sources.github_list import is_short, job_link, twin_key
from jobbot_engine.sources.http import HostResting, NotThere, OutOfTime, Refused, TurnedAway, Waits
from jobbot_engine.sources.still_open import Said, ask_all
from jobbot_engine.store.db import KnownRow, SkippedRow, Store
from jobbot_engine.store.rows import Head, ListRow, SourceState

log = logging.getLogger(__name__)
# All the description a GitHub list gives a posting (sources/github_list.py).
_LIST_LINE = re.compile(r"(Sponsorship: [^\n]*)?")

TIME_LIMIT = 90  # seconds of wall-clock time per source
# Kinds whose detail costs a request; the others carry everything in their listing.
_DETAIL_REQUESTS = {"greenhouse", "workday", "ashby", "netflix", "ibm"}
# The listing hash a store migration gives a posting to read again (store/migrations.py). Those take at most
# REREADS of a board's details a run, so a new posting isn't held behind them.
READ_AGAIN = ""
REREADS = 10
# And at most this many across a whole run's boards: each one read again is sent again, ~3 database writes
# in the app, and the account's 100,000 a day are shared with staging. ~250 runs a day read ~3,000.
RUN_REREADS = 12


class Rereads:
    """A run's share of postings to read again, taken by its boards' threads in turn."""

    def __init__(self, left: int = RUN_REREADS) -> None:
        self.left = left
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.left <= 0:
                return False
            self.left -= 1
            return True


# New or changed list postings whose pages are read as they're found; a new list's thousands wait for later.
DESCRIBE_NOW = 40
# The meta key, with a board's id, of how many of its people's searches it answered: its next run takes the
# ones after them.
_TAKEN = "searches taken:"
# The meta key, with a board's id, of when each of its people's searches was last read whole (JSON), for a
# board that reads each over the time since (LinkedIn).
_READ = "searches read:"
# Seconds a source spends reading its new list postings' pages, so what the boards found is sent soon.
DESCRIBE_FOR = 15
# Short links whose job link is asked in a run, a fraction of a second each; a row whose link isn't known yet
# waits for a later run, which asks the next ones.
FOLLOW_NOW = 200
# Short links that may fail in a run before the rest wait for the next: the host is likely down.
FOLLOW_FAILURES = 3
# Postings a list dropped whose jobs' own sites are asked in a run whether they're still open, and the
# seconds it takes at most. One found open is asked again every ASK_EVERY until it isn't; one whose site
# doesn't answer ASK_RETRY later, and after ASK_TRIES in a row, about a day, the list's word is taken.
ASK_NOW = 40
# How many of those are ones closed before the sites were asked: few, since each that's open is written to the
# database again with everyone's decision on it (about 10 rows of the 100,000 a day there are).
ASK_CLOSED = 5
ASK_FOR = 15
ASK_EVERY = timedelta(hours=6)
ASK_RETRY = timedelta(hours=2)
# A closed one waits longer: over 200 of them are on sites that turn jobbot away, and asked every 2 hours
# those would take every place from the ones never asked.
ASK_CLOSED_RETRY = timedelta(days=1)
ASK_TRIES = 12
# A site that turns the run away (a bot check, or too many asks) hasn't been asked, so that's no try; but
# after this long since the list had the job, the list's word is taken then too.
ASK_PATIENCE = timedelta(days=4)
_TWIN_WINDOW = timedelta(days=30)
# When a job was last seen on its board is written again only once it's a day old, plus its board's own share
# of another day, so they don't all come due in one run: it tells only what's been gone for 30 days. Until
# 2026-12-19 every check wrote it for every job, the skipped ones too: 13,000 to 19,000 rows a run, which was
# more than the server's disk could keep up with.
_SEEN_AGAIN_MINUTES = 1440
_BUSY = 5
_EMPTIED = "emptied:"  # a list that really has emptied, until it has a row again
_EMPTY = "answered with no openings, though it had"
# The jobs a person's Kind of job skipped that a source keeps as examples, for the person to see.
EXAMPLES = 20


@dataclass
class Skips:
    """How many of a source's jobs one person's Kind of job skipped, and the first few (company, title,
    why)."""

    count: int = 0
    examples: list[tuple[str, str, str]] = field(default_factory=lambda: [])


@dataclass
class SourceResult:
    source_id: str
    postings_new: list[Posting] = field(default_factory=lambda: [])
    postings_changed: list[Posting] = field(default_factory=lambda: [])
    closed: list[str] = field(default_factory=lambda: [])
    skipped: int = 0
    # Each person's skips here, whether or not someone else collected the job.
    skipped_for: dict[str, Skips] = field(default_factory=lambda: {})
    # New postings of jobs everyone's Kind of job left out on an earlier read, under the same title: listed
    # all along, so not news.
    left_out: set[str] = field(default_factory=lambda: set())
    error: str | None = None
    partial: bool = False
    # Some of its postings' details couldn't be read: those are new again next time.
    unread: bool = False
    # Why it wasn't read this run and waits, unchecked, for the next: the run's reading time ran out, or the
    # board's host turned the run away. None when it was read.
    later: str | None = None
    # The host (resting_key) whose bot check kept it unread: it can't be read, and isn't failing.
    blocked: str | None = None
    # The changed postings that were closed and are open again: found before, so not news.
    reopened: set[str] = field(default_factory=lambda: set())
    # The company boards its postings' pages link to, as (kind, org, company): the catalogue grows by them.
    boards: list[tuple[SourceKind, str, str]] = field(default_factory=lambda: [])
    # What a release's search goes by (release_search.py): the listings the board gave, those our own code
    # failed on, and whether it failed on the whole board.
    listed: int = 0
    crashed: int = 0
    broke: bool = False


def is_ours(error: Exception) -> bool:
    """Whether a crash is our code's: a connection that broke (requests' errors are OSErrors) isn't."""
    return not isinstance(error, OSError)


def read_source(
    source: Mapping[str, Any],
    users: Sequence[Mapping[str, Any]],
    store: Store,
    http: Any,
    now: datetime,
    details_budget: int = 25,
    start_by: float | None = None,
    stop_by: float | None = None,
    describe_now: int = DESCRIBE_NOW,
    rereads: Rereads | None = None,
    most: int | None = None,
) -> SourceResult:
    """`start_by` and `stop_by` are the run's reading time (time.monotonic()): a source not started by the
    first waits for the next run, and one still being read at the second stops where it is. `rereads` is the
    run's share of postings to read again, shared by its boards. With `most`, only that many postings are
    taken, and the rest are left as a board cut short leaves them (a release's search, release_search.py)."""
    result = SourceResult(source["id"])
    if start_by is not None and time.monotonic() > start_by:
        result.later = "this run's reading time ran out"
        return result
    try:
        start = int(store.get_meta(_TAKEN + source["id"]) or 0)
        read_at = json.loads(store.get_meta(_READ + source["id"]) or "{}")
        reader, wants = READERS[source["kind"]], wants_of(users, start=start)
        wants = replace(wants, read_at=read_at, now=now, stop_by=stop_by)
        if is_searched(reader, wants):
            listings = reader.search(source["org"], source["company"], http, wants)
        else:
            listings = reader.openings(source["org"], source["company"], http)
    except Waits as error:
        if isinstance(error, HostResting):
            mark_turned_away(store, source["id"], now)
            result.blocked = error.blocked
        result.later = error.why
        return result
    except TurnedAway as error:  # asking us to slow down, or a bot check: not a failure of the board's
        mark_turned_away(store, source["id"], now)
        result.later, result.blocked = HostResting.why, error.blocked
        return result
    except SourceError as error:
        return _failed(store, result, str(error), now)
    except Exception as error:  # a reader's bug or a board's odd answer: this source fails, the run goes on
        result.broke = is_ours(error)
        return _failed(store, result, f"jobbot couldn't read it: {type(error).__name__}: {error}", now)
    result.listed = len(listings)
    if stop_by is not None and time.monotonic() > stop_by:  # its answer came too late to take any of it
        result.later = OutOfTime.why
        return result
    if taken := getattr(listings, "taken", 0):  # its answers are kept: its next run takes the searches after
        store.set_meta(_TAKEN + source["id"], str(start + taken))
    if (read := getattr(listings, "read_at", None)) is not None:
        store.set_meta(_READ + source["id"], json.dumps(read, sort_keys=True))
    # A window of a board (the newest pages, or what changed lately) can't say what's gone.
    whole = getattr(listings, "complete", True)
    state = store.source_state(source["id"])
    emptied = False
    if whole and not listings and state is not None and state.open_count >= _BUSY:
        if not _empty_for_a_while(state) and not store.get_meta(_EMPTIED + source["id"]):
            return _failed(store, result, f"{_EMPTY} {state.open_count} open", now)
        emptied = True  # the third empty answer in a row: the board really has emptied
    # A list's jobs' sites are asked over many runs, each of which finds it empty again.
    known_empty = source["kind"] == "github_list" and bool(store.get_meta(_EMPTIED + source["id"]))
    if source["kind"] == "github_list" and (emptied or listings) and emptied != known_empty:
        store.set_meta(_EMPTIED + source["id"], "yes" if emptied else "")
    reading = _Reading(source, users, store, http, now, details_budget, result, stop_by, describe_now)
    reading.run_rereads = rereads or Rereads()
    taken = reading.take(listings, most)
    if not reading.resting and reading.details_tried and reading.details_failed == reading.details_tried:
        count = reading.details_tried
        noun = "posting's details" if count == 1 else "postings' details"
        message = f"none of its {count} new {noun} could be read: {reading.last_error}"
        return _failed(store, result, message, now)
    store.seen(reading.unchanged, now)
    rounds = getattr(listings, "rounds", 1)
    open_count = reading.close_missing(by_absence=whole and taken, at_once=emptied, rounds=rounds)
    store.record_check(source["id"], True, None, now, found=len(result.postings_new), open_count=open_count)
    return result


def wants_of(users: Sequence[Mapping[str, Any]], start: int | None = None) -> Wants:
    """What these people want a board searched for besides internships, and in which countries. A board
    searched by role (LinkedIn) gets each person's role words, kinds and countries besides. A board takes a
    few searches a run: the next ones after the `start` it answered before, so every one comes round in
    turn."""
    queries: list[str] = []
    countries: set[str] = set()
    anywhere = False
    roles: list[str] = []
    levels: set[str] = set()
    where: set[str] = set()
    nowhere_chosen = False
    groups: list[RoleSearch] = []
    for person in users:
        rules = person["settings"]["rules"]
        places = rules["places"]
        chosen = expand(places["chosen"]) if places["on"] else set[str]()
        own = role_words(person["settings"])
        if own:
            kinds = searched_kinds(person["settings"])
            groups.append(RoleSearch(tuple(own), frozenset(kinds), frozenset(chosen) if chosen else None))
            roles += own
            levels |= kinds
            nowhere_chosen = nowhere_chosen or not chosen
            where |= chosen
        words = searches(person["settings"])
        if not words:
            continue
        queries += words
        anywhere = anywhere or not chosen
        countries |= chosen
    unique = tuple(dict.fromkeys(queries))
    by_role = tuple(dict.fromkeys(roles))
    return Wants(
        unique,
        None if anywhere or not unique else frozenset(countries),
        by_role,
        frozenset(levels),
        None if nowhere_chosen or not by_role else frozenset(where),
        tuple(groups),
        start,
    )


def is_searched(reader: object, wants: Wants) -> TypeGuard[Searches]:
    """Whether a board is searched rather than read whole: for words beyond internships, or by role."""
    by_role = bool(wants.roles) and getattr(reader, "by_role", False)
    return isinstance(reader, Searches) and (bool(wants.queries) or by_role)


def _empty_for_a_while(state: SourceState) -> bool:
    """Two empty answers already, in a row: a third means the board has emptied, not glitched."""
    return state.consecutive_failures >= 2 and (state.last_error or "").startswith(_EMPTY)


def _was_closed(row: KnownRow | None) -> bool:
    return row is not None and row.closed_at is not None


def _failed(store: Store, result: SourceResult, error: str, now: datetime) -> SourceResult:
    store.record_check(result.source_id, False, error[:500], now, found=0, open_count=0)
    result.error = error[:500]
    return result


class _Reading:
    def __init__(
        self,
        source: Mapping[str, Any],
        users: Sequence[Mapping[str, Any]],
        store: Store,
        http: Any,
        now: datetime,
        budget: int,
        result: SourceResult,
        stop_by: float | None = None,
        describe_now: int = DESCRIBE_NOW,
    ) -> None:
        self.source, self.users, self.store, self.http, self.now = source, users, store, http, now
        self.follows = {user["user_id"]: tuple(f["company"] for f in user["follows"]) for user in users}
        self.budget, self.result, self.stop_by, self.describe_now = budget, result, stop_by, describe_now
        self.rereads = REREADS
        self.run_rereads = Rereads()
        # The board's host asked us to slow down, or the run's time ran out: the rest waits for the next run.
        self.resting = False
        self.seen_ids: set[str] = set()
        share = offset(source["id"], _SEEN_AGAIN_MINUTES)
        self.seen_since = now - timedelta(minutes=_SEEN_AGAIN_MINUTES + share)
        # The unchanged postings to mark as seen: missing at the last check, or last marked too long ago.
        self.unchanged: list[str] = []
        self.skipped: list[SkippedRow] = []
        self.list_rows: list[ListRow] = []
        # New or changed postings whose listings carry no description (PAGE_KINDS), whose pages are read once
        # every listing is taken.
        self.to_describe: list[tuple[Listing, KnownRow | None, str]] = []
        self.listed = listed = source["kind"] == "github_list"
        self.twins, self.native_links = self._natives() if listed else (set[str](), set[str]())
        self.dates = self._other_lists_dates() if listed else dict[str, datetime]()
        # Short links, and where they lead, as this run knows them; how many more it may ask.
        self.links: dict[str, str] = {}
        self.follow_left = FOLLOW_NOW
        self.follow_failed = 0
        self.details_tried = 0
        self.details_failed = 0
        self.last_error = ""
        self.reopened_by_site = 0

    def _natives(self) -> tuple[set[str], set[str]]:
        """The jobs jobbot read lately on their own boards, by company and title (twin_key) and by link
        (job_link): a list names the company and words the title its own way, but links to the same job."""
        twins: set[str] = set()
        links: set[str] = set()
        for posting in self.store.recent_natives(self.now - _TWIN_WINDOW):
            twins.add(twin_key(posting.company, posting.title))
            links.update(key for key in (job_link(posting.url), job_link(posting.apply_url)) if key)
        return twins, links

    def _other_lists_dates(self) -> dict[str, datetime]:
        """The earliest date the other lists give each job, by its link (link_key)."""
        dates: dict[str, datetime] = {}
        for url, posted in self.store.list_dates(besides=self.source["id"]):
            key = job_link(url)
            if key is not None and (key not in dates or posted < dates[key]):
                dates[key] = posted
        return dates

    def take(self, listings: Sequence[Listing], most: int | None = None) -> bool:
        """Every listing, until the source's time is up or `most` are kept. True if all of them were taken."""
        stop = time.monotonic() + TIME_LIMIT
        if self.stop_by is not None:
            stop = min(stop, self.stop_by)
        complete = True
        for listing in listings:
            if time.monotonic() > stop or (most is not None and self._taken() >= most):
                self.result.partial, complete = True, False
                break
            try:
                self._one(listing)
            except Exception as error:  # one bad listing never stops the rest
                self.result.crashed += is_ours(error)
                log.exception("%s: couldn't take listing %s", self.source["id"], listing.external_id)
        self.store.record_skipped(self.skipped, self.seen_since)
        self.store.record_list_rows(self.list_rows, self.seen_since)
        self.store.used_short_links(self.links, self.now, self.seen_since)
        self.result.skipped = len(self.skipped)
        self._describe(stop)
        return complete

    def _taken(self) -> int:
        result = self.result
        return len(result.postings_new) + len(result.postings_changed) + len(self.to_describe)

    def _one(self, listing: Listing) -> None:
        pid = posting_id(listing.kind, listing.org, listing.external_id or listing.url)
        self.seen_ids.add(pid)
        why = {
            user["user_id"]: skip_reason(
                listing.title,
                user["settings"],
                follows_any(self.follows[user["user_id"]], listing.company, listing.org),
            )
            for user in self.users
        }
        for user_id, said in why.items():
            if said is not None:
                skips = self.result.skipped_for.setdefault(user_id, Skips())
                skips.count += 1
                if len(skips.examples) < EXAMPLES:
                    skips.examples.append((listing.company, listing.title, said))
        if all(said is not None for said in why.values()):
            self.skipped.append(
                SkippedRow(
                    listing.source_id,
                    listing.external_id,
                    listing.company,
                    listing.title,
                    listing.location,
                    self.now,
                )
            )
            return
        if listing.kind == "github_list":
            followed = self._followed(listing)
            if followed is None:
                self.result.partial = True
                return
            listing = followed
            self.list_rows.append(
                ListRow(
                    listing.source_id, listing.external_id, listing.company, listing.title, listing.url,
                    listing.alias, listing.posted_at, self.now, listing.degrees,
                )
            )  # fmt: skip
        head = self.store.head(pid)
        if self._native_copy_exists(listing):
            if head is not None and head.closed_at is not None:
                # Its board knows better than the list whether it's open, so the job's site settles it.
                if head.ask_after is None:
                    self.store.ask_again(pid, self.now, 1)
            elif head is not None and head.missing_count:
                self.unchanged.append(pid)
            return
        if head is None and self.store.skipped_title(listing.source_id, listing.external_id) == listing.title:
            self.result.left_out.add(pid)
        if listing.kind == "github_list":
            listing = self._dated(listing, head)
        hashed = listing_hash(listing)
        if head is not None and head.kept and head.listing_hash == hashed:
            if head.closed_at is None:
                if head.missing_count or head.last_seen_at < self.seen_since:
                    self.unchanged.append(pid)
                return
            if head.deadline is not None and head.deadline <= self.now:
                return  # closed because its deadline passed; still listed, but it stays closed
        row = self.store.known(pid) if head is not None else None  # its record is read only from here on
        if row is not None and row.listing_hash == hashed and row.record_json is not None:
            stored = row.posting()
            if stored is not None:
                self._keep(replace(stored, closed_at=None), hashed, changed=True, reopened=True)
                return
        self._build(listing, row, hashed)

    def _followed(self, listing: Listing) -> Listing | None:
        """The row with its short link replaced by the job's own link, or None while that isn't known: it
        waits for the next run. A link that fails waits alone; once the host turns the run away, or a few
        links fail, the rest wait too."""
        if not is_short(listing.url):
            return listing
        link = self.links.get(listing.url) or self.store.short_link(listing.url)
        if link is None:
            if self.follow_left <= 0:
                return None
            self.follow_left -= 1
            try:
                link = self.http.location(
                    listing.url, what=f"the link to {listing.company}'s {listing.title}"
                )
            except (NotThere, Refused):
                link = listing.url  # it leads nowhere: the row is kept as the list has it
            except (TurnedAway, Waits) as error:
                log.warning("%s: short links wait for the next run: %s", self.source["id"], error)
                self.follow_left = 0
                return None
            except SourceError as error:
                log.warning("%s: a short link waits for the next run: %s", self.source["id"], error)
                self.follow_failed += 1
                if self.follow_failed >= FOLLOW_FAILURES:
                    self.follow_left = 0
                return None
            self.store.keep_short_link(listing.url, link, self.now)
        self.links[listing.url] = link
        return replace(listing, url=link, alias=native_id(link) or listing.alias)

    def _dated(self, listing: Listing, head: Head | None) -> Listing:
        """A list dates a job the day it added it, so the job was posted by the earliest day a list gives,
        or gave: the date it's stored with stands once the other list's row is gone."""
        key = job_link(listing.url)
        dates = [
            listing.posted_at,
            self.dates.get(key) if key is not None else None,
            head.posted_at if head is not None else None,
        ]
        earliest = min((d for d in dates if d is not None), default=None)
        return listing if earliest == listing.posted_at else replace(listing, posted_at=earliest)

    def _native_copy_exists(self, listing: Listing) -> bool:
        if listing.kind != "github_list":
            return False
        if listing.alias and self.store.head(listing.alias) is not None:
            return True
        link = job_link(listing.url)
        if link is not None and link in self.native_links:
            return True
        return twin_key(listing.company, listing.title) in self.twins

    def _build(self, listing: Listing, row: KnownRow | None, hashed: str) -> None:
        if listing.kind in PAGE_KINDS:
            self.to_describe.append((listing, row, hashed))
            return
        detail = None
        if self.resting:
            self.result.partial = True
            return
        if listing.kind in _DETAIL_REQUESTS:
            again = row is not None and row.listing_hash == READ_AGAIN
            if self.budget <= 0 or (again and (self.rereads <= 0 or not self.run_rereads.take())):
                self.result.partial = True
                return
            self.budget -= 1
            self.rereads -= again
        self.details_tried += 1
        try:
            detail = READERS[listing.kind].detail(listing, self.http)
        except (TurnedAway, Waits) as error:  # not a failure of the board's: the rest waits for the next run
            log.warning("%s: details wait for the next run: %s", self.source["id"], error)
            self.resting = self.result.partial = True
            return
        except SourceError as error:
            log.warning("%s: no details for %s: %s", self.source["id"], listing.external_id, error)
            self.details_failed += 1
            self.result.unread = True
            self.last_error = str(error)
            return  # still new next time, so it's tried again
        first_seen = row.first_seen_at if row is not None else self.now
        posting = to_posting(listing, detail, first_seen)
        if row is not None and row.content_hash == posting.content_hash and row.closed_at is None:
            self.store.upsert_known(posting, hashed, self.now)
            return
        self._keep(posting, hashed, changed=row is not None, reopened=_was_closed(row))

    def _describe(self, stop: float) -> None:
        """Read the new and changed postings' pages, 8 at once, until the source's time is up, and keep each
        posting. One not read is kept as the list has it, and described later in the run's spare time."""
        now = self.to_describe[: self.describe_now]
        texts = describe_all(
            self.http,
            [listing.url for listing, _, _ in now],
            min(stop, time.monotonic() + DESCRIBE_FOR),
            [listing.location for listing, _, _ in now],
        )
        texts += [None] * (len(self.to_describe) - len(now))
        for (listing, row, hashed), text in zip(self.to_describe, texts, strict=True):
            try:
                self._keep_listed(listing, row, hashed, text)
            except Exception as error:  # one bad listing never stops the rest
                self.result.crashed += is_ours(error)
                log.exception("%s: couldn't take listing %s", self.source["id"], listing.external_id)

    def _keep_listed(self, listing: Listing, row: KnownRow | None, hashed: str, text: Read) -> None:
        """Keep a posting whose listing has no description with what its page said (describe_all)."""
        description, described_at, location = listing.description or "", None, listing.location
        empty = False
        stored = row.posting() if row is not None else None
        # By the link its short one leads to, so the same page isn't taken for another.
        moved = stored is not None and self.links.get(stored.url, stored.url) != listing.url
        if row is not None and row.described_at is None and stored is not None:
            # Waiting to be read again (store/migrations.py) if it says more than the list's own line does.
            stored = None if _LIST_LINE.fullmatch(stored.description or "") else stored
        if (
            row is not None
            and stored is not None
            and not moved
            and not (isinstance(text, Page) and text.text)
        ):
            # Its page said something before and nothing now: what it said still stands, and so does the
            # country its job's own record corrected, when the list still names the same places.
            description, described_at = stored.description, row.described_at
            kept = countries_in(stored.location)
            if kept and keep_countries(listing.location, kept) == stored.location:
                location = stored.location
            elif names_a_country(listing.location) and stored.location != listing.location:
                described_at = None  # the list names other places now: its record is asked again later
        elif isinstance(text, Page):
            description = with_page(description, text.text)
            empty = text.empty
            described_at = None if empty else self.now
            self.result.boards.extend((kind, org, listing.company) for kind, org in text.boards)
            if text.country is not None:
                location = keep_countries(listing.location, [text.country])
        detail = replace(from_listing(listing), description=description, location=location)
        posting = to_posting(listing, detail, row.first_seen_at if row is not None else self.now)
        if row is not None and row.content_hash == posting.content_hash and row.closed_at is None:
            self.store.upsert_known(posting, hashed, self.now)
        else:
            self._keep(posting, hashed, changed=row is not None, reopened=_was_closed(row))
        if moved:
            self.store.new_page(posting.id)
        self.store.described(posting.id, described_at)
        if empty:
            self.store.tried(posting.id, self.now, PAGE_WAITS)

    def _keep(self, posting: Posting, hashed: str, changed: bool, reopened: bool = False) -> None:
        # Queued first: a posting the outbox refuses isn't stored either, so it's tried again next run.
        self.store.enqueue("posting", posting.to_record())
        self.store.upsert_known(posting, hashed, self.now)
        if reopened:
            self.result.reopened.add(posting.id)
        (self.result.postings_changed if changed else self.result.postings_new).append(posting)

    def close_missing(self, by_absence: bool, at_once: bool = False, rounds: int = 1) -> int:
        """Close what's past its deadline and, when the answer was the whole board, what's missing twice
        (or at once, when the board has emptied; or once more than the `rounds` its searches take to come
        round). One a list dropped closes only as its job's own site says. Return how many stay open."""
        rows = self.store.open_postings(self.source["id"])
        gone: list[Head] = []
        jobs = {job for row in self.list_rows if (job := job_link(row.url)) is not None}
        for row in rows:
            if row.deadline is not None and row.deadline <= self.now:
                self._close(row, row.deadline)
            elif self._seen(row) or not by_absence:
                continue
            elif self.listed and self._link(row) in jobs:  # the list has the job under another link
                if row.missing_count or row.last_seen_at < self.seen_since:
                    self.store.seen([row.posting_id], self.now)
            elif not at_once and row.missing_count < rounds:
                self.store.set_missing(row.posting_id, row.missing_count + 1)
            elif not self.listed:
                self._close(row, self.now)
            elif row.ask_after is None or row.ask_after <= self.now:
                gone.append(row)
        if self.listed and by_absence:
            self._ask_sites(gone, jobs)
        return len(rows) - len(self.result.closed) + self.reopened_by_site

    def _link(self, row: Head) -> str | None:
        """The job a stored posting's link names (job_link)."""
        return job_link(self._site(row))

    def _site(self, row: Head) -> str:
        """A stored posting's link, or where it leads when it's a short one."""
        return (self.store.short_link(row.url) if is_short(row.url) else None) or row.url

    def _ask_sites(self, gone: list[Head], jobs: set[str]) -> None:
        """Ask the job's own site about each posting the list dropped: open, it stays open; else it closes.
        In the places left, ask about those closed before the sites were asked: open, they open again."""
        asked = gone[:ASK_NOW]
        most = min(ASK_CLOSED, ASK_NOW - len(asked))
        asked += self.store.closed_to_ask(self.source["id"], self.now, most)
        stop = time.monotonic() + ASK_FOR
        if self.stop_by is not None:
            stop = min(stop, self.stop_by)
        # One the list has under another link is open as the list says, unless its own board knows better.
        relisted = [
            row.closed_at is not None
            and row.posting_id not in self.seen_ids
            and (link := self._link(row)) in jobs
            and link not in self.native_links
            for row in asked
        ]
        left = [row for row, back in zip(asked, relisted, strict=True) if not back]
        said = iter(ask_all(self.http, [self._site(row) for row in left], self.now, stop))
        for row, back in zip(asked, relisted, strict=True):
            answer = True if back else next(said)
            try:
                self._answered(row, answer)
            except Exception:  # one posting failing never stops the rest
                log.exception("%s: couldn't take what %s's site said", self.source["id"], row.posting_id)

    def _answered(self, row: Head, said: Said) -> None:
        tries = row.missing_count + 1
        if said is None:  # not asked in time: a later run asks
            return
        later = self.now + (ASK_RETRY if row.closed_at is None else ASK_CLOSED_RETRY)
        away = isinstance(said, Waits | TurnedAway)
        if away and (row.closed_at is not None or self.now - row.last_seen_at < ASK_PATIENCE):
            self.store.ask_again(row.posting_id, later, row.missing_count)
        elif isinstance(said, SourceError) and not away and tries <= ASK_TRIES:
            self.store.ask_again(row.posting_id, later, tries)
        elif said is not True:
            if row.closed_at is None:
                self._close(row, self.now)
            else:  # still on the list, it's asked again now and then
                again = self.now + ASK_EVERY if row.posting_id in self.seen_ids else None
                self.store.ask_again(row.posting_id, again, 1)
        else:
            if row.closed_at is not None and not self._reopen(row):
                return
            self.store.found_open(row.posting_id, self.now, self.now + ASK_EVERY)

    def _reopen(self, row: Head) -> bool:
        stored = self.store.known(row.posting_id)
        posting = stored.posting() if stored is not None else None
        if stored is None or posting is None:  # pruned: nothing left to show
            self.store.ask_again(row.posting_id, None, row.missing_count)
            return False
        self._keep(replace(posting, closed_at=None), stored.listing_hash, changed=True, reopened=True)
        self.reopened_by_site += 1
        return True

    def _seen(self, row: Head) -> bool:
        """Whether this read listed the posting's job. A posting left under the board's id in another letter
        case (open_postings) is its job's other copy: listed when the job is, under the board's own id."""
        if row.source_id == self.source["id"]:
            return row.posting_id in self.seen_ids
        source = self.source
        return posting_id(source["kind"], source["org"], row.external_id) in self.seen_ids

    def _close(self, row: Head, at: datetime) -> None:
        stored = self.store.known(row.posting_id)
        posting = stored.posting() if stored is not None else None
        self.store.enqueue("closed", {"posting_id": row.posting_id, "closed_at": stamp(at)})
        if posting is None:  # pruned: closing needs only the id and the time
            self.store.close_known(row.posting_id, at, row.missing_count + 1)
        else:
            closed = replace(posting, closed_at=at)
            self.store.upsert_known(closed, row.listing_hash, row.last_seen_at, row.missing_count + 1)
        if row.ask_after is not None:
            self.store.ask_again(row.posting_id, None, row.missing_count + 1)
        self.result.closed.append(row.posting_id)
