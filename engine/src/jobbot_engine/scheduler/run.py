"""One run: read the sources that are due, judge what changed, send it all, and say how it went.

Finding goes first and alone: the boards, then the lists, judging what they found, and sending it, which is
what makes the app's alerts. Only after all of that is sent does the rest get the time left: the comparison
with the lists, judging what someone has no decision about, judging open postings again after a change of
rules or once a list gives its job's degrees, then reading the pages of list postings stored without a
description. When the app says its day's writes are running low, the judging and all after it waits for the
next day (ApiClient.extra_waits). None can delay or cut short a board, and what they don't finish carries on
next run.

The run summary is sent last, after everything it describes, and doubles as the heartbeat the app's watchdog
reads; when the run's time ran out before everything was sent, it goes ahead of what waits. A run that
finds another still going leaves everything alone.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import zip_longest
from typing import Any

from jobbot_engine import __version__
from jobbot_engine.api_client.client import ApiClient, ApiError, ContractError, FlushResult, flush
from jobbot_engine.coverage.compare import report
from jobbot_engine.coverage.misses import act
from jobbot_engine.coverage.moved import dead, moved
from jobbot_engine.model import Posting, SourceKind, content_hash, parse_stamp, stamp
from jobbot_engine.places import keep_countries
from jobbot_engine.repeats import Copies
from jobbot_engine.rules import goes_by_degrees
from jobbot_engine.scheduler import decide
from jobbot_engine.scheduler.decide import decide_for_user, kept_since, settings_key, users_by_source
from jobbot_engine.scheduler.due import due_sources
from jobbot_engine.scheduler.fit import score_new
from jobbot_engine.scheduler.follow_boards import boards_for_follows
from jobbot_engine.scheduler.grow import grown, held
from jobbot_engine.scheduler.picks import pick
from jobbot_engine.scheduler.read import EXAMPLES, Rereads, SourceResult, is_ours, read_source
from jobbot_engine.sources.describe import FULL, PAGE_KINDS, PAGE_WAITS, Page, describe_all, with_page
from jobbot_engine.sources.http import Http
from jobbot_engine.store.db import KnownRow, Store
from jobbot_engine.store.outbox import MOST, OutboxKind
from jobbot_engine.upgrade import upgrade_settings

log = logging.getLogger(__name__)

# How many boards are read at once, Workday's in places of their own. Each of those takes several asks, about
# 5 seconds in all, and ~85 of them a run held most of 8 shared places while boards that answer in one waited.
# They're all one host, which turned the server away for 8 days when asked too much: never over 8 at
# once, one of them for the jobs a list dropped (sources/still_open.py).
WORKERS = 8
WORKDAY_WORKERS = 7
# The run's clock, in seconds from its start, so it ends inside its unit's 4 minutes (240 s). No board starts
# after READ_START_BY, a board's reading stops at READ_STOP_BY, and nothing is asked of a board after
# ASK_UNTIL (an answer still arriving is cut off then). The lists always start, after the last board, and are
# read and asked until LISTS_UNTIL: a list is thousands of rows, about 2 s each on a laptop. What waits is
# read next run, as the oldest due, and the summary says what waited and why. The comparison starts, and
# judging open postings again (there can be 11,000) goes on, only until OTHER_UNTIL. No batch is sent after
# SEND_UNTIL: the rest waits, in order, to go first next run. The summary, the app's heartbeat, goes ahead of
# what waits, until SUMMARY_UNTIL: a request may take 15 s.
READ_START_BY = 100.0
READ_STOP_BY = 130.0
ASK_UNTIL = 150.0
LISTS_UNTIL = 180.0
OTHER_UNTIL = 200.0
SEND_UNTIL = 218.0
SUMMARY_UNTIL = 224.0
PRUNE_UNTIL = 228.0
PRUNE_EVERY = timedelta(hours=6)
# Picking for a new account comes before judging again, describing and scoring, and gets this much of their
# time, so a count that keeps starting over (their settings saved as they're edited) never takes it all.
NEWCOMER_PICK_SECONDS = 30.0
# The kinds of record finding sends: postings, their closing, and decisions, which make the app's alerts.
FOUND: tuple[OutboxKind, ...] = ("posting", "decision", "closed")
# The most days a person keeps postings (schema/settings.json, keep_days): what judging again looks over.
WINDOW = timedelta(days=30)
COVERAGE_EVERY = timedelta(minutes=15)
# How long a host behind a bot check is left alone: a run tries it again after this, in case it was lifted.
BLOCKED_REST = timedelta(hours=6)
_FIRST = "first check:"  # meta, with a source's id: when its first check began, "" once it's done
# The longest a first check stays quiet: one posting that never reads can't silence its board for good.
FIRST_CHECK_FOR = timedelta(hours=6)
_BLOCKED = "blocked hosts"  # meta: {host: when its rest is over}
# List postings stored without a description whose pages a run reads, least tried and newest first. With a
# run every 5 minutes, the 6,120 open when descriptions began to be read take about half a day.
DESCRIBE_EACH = 40
# List rows whose postings are judged by their degrees before they're marked done.
DEGREES_EACH = 200
Clock = Callable[[], datetime]


def run_once(api: ApiClient, store: Store, http: Any, now: Clock) -> dict[str, Any] | None:
    """The run's summary, or None if it couldn't start: another run holds the lock, or there's no config."""
    started = now()
    owner = str(uuid.uuid4())
    if not store.try_lock(owner, started):
        held = json.loads(store.get_meta("lock") or "{}")
        log.warning("previous run still going since %s", held.get("since"))
        return None
    try:
        return _Run(api, store, http, now, started, owner).go()
    finally:
        store.unlock(owner)
        if isinstance(http, Http):
            http.close()


class _Run:
    most: int | None = None  # the postings taken of each board; a release's search takes only a few

    def __init__(
        self,
        api: ApiClient,
        store: Store,
        http: Any,
        now: Clock,
        started: datetime,
        owner: str,
    ) -> None:
        self.api, self.store, self.http, self.now = api, store, http, now
        self.started, self.run_id = started, owner
        self.clock = clock = time.monotonic()
        self.other_by = clock + OTHER_UNTIL
        self.send_by, self.summary_by = clock + SEND_UNTIL, clock + SUMMARY_UNTIL
        self.start_by, self.stop_by = clock + READ_START_BY, clock + READ_STOP_BY
        self.resting = self._still_blocked()
        self._ask_until(ASK_UNTIL, start=True)
        self.problems: list[dict[str, str]] = []
        self.results: list[SourceResult] = []
        self.users: dict[str, list[dict[str, Any]]] = {}
        self.checked: dict[str, str] = {}
        self.blocked: dict[str, str] = {}  # sources a bot check kept unread, and its host
        # Sources left unread for the next run, by why.
        self.waiting: dict[str, list[str]] = {}
        # Sources still on their first check, which takes a big board several runs (read.py takes 25 details a
        # run): what they find now was there all along, and sends no alerts.
        self.baseline: set[str] = set()
        # The open postings by job, for Repeats: kept up to date as sources are read.
        self.copies = Copies(store.open_copies())
        # Company boards the pages read this run link to, as (kind, org, company) (scheduler/grow.py).
        self.boards: list[tuple[SourceKind, str, str]] = []

    def go(self) -> dict[str, Any] | None:
        config = self._config()
        if config is None:
            log.error("the run can't start: the app gave no config, and none was saved from an earlier run")
            return None
        self.users = users_by_source(config)
        due = due_sources(config, self.store, self.started)
        self._read(config, [s for s in due if s["kind"] != "github_list"], self.start_by, self.stop_by)
        # The lists come last, so the native copies found this run are known when the rows are compared. They
        # always start: behind slow boards they'd otherwise never be read.
        self._ask_until(LISTS_UNTIL)
        lists = [s for s in due if s["kind"] == "github_list"]
        self._read(config, lists, None, self.clock + LISTS_UNTIL)
        found = self._send_found()
        if found.waits:
            self._say_waits()
        elif found.error:
            self._problem("api", f"Some of what this run found couldn't be sent yet: {found.error}")
        # The rest of the run's work gets the time left, and only once what it found is all sent. A record the
        # app refused isn't waiting on the app: the last flush, taking the rest, sets it aside.
        went = found.error is None or found.refused
        self._ask_until(OTHER_UNTIL)
        if not found.waits and any(source["kind"] == "github_list" for source in config["sources"]):
            self._coverage(config, found_sent=went)
        if went:
            self._follow(config)
            self._pick(config, newcomers=True)  # a new account has nothing to see until its boards are picked
            # What can wait stops when the app says so, and a later run carries on where it stopped.
            for work in (
                self._sweep,
                self._rejudge,
                self._by_degrees,
                self._describe,
                self._score,
                self._pick,
            ):
                if not self.api.extra_waits:
                    work(config)
            self._grow(config)
            rest = flush(self.store, self.api, until=self.send_by)
            if rest.waits:
                self._say_waits()
            elif rest.error:
                self._problem(
                    "api", f"The comparison or judging again couldn't all be sent yet: {rest.error}"
                )
        else:
            self._grow(config)  # waits in the outbox with the rest
        # Records set aside by this flush or by the last run's final one, which no summary has named yet.
        count, reason = self.store.set_aside_news()
        if count:
            noun = "1 record the app refused was" if count == 1 else f"{count} records the app refused were"
            self._problem("api", f"{noun} set aside, kept 30 days; the first: {reason}"[:500])
        for why, waiting in self.waiting.items():
            noun = "1 source waits" if len(waiting) == 1 else f"{len(waiting)} sources wait"
            names = ", ".join(sorted(waiting)[:10]) + (", and more" if len(waiting) > 10 else "")
            self._problem("sources", f"{noun} for the next run, unread ({why}): {names}")
        partial = sorted(source["company"] for source in due if self._partial(source["id"]))
        if partial:
            noun = "1 source was" if len(partial) == 1 else f"{len(partial)} sources were"
            names = ", ".join(partial[:10]) + (", and more" if len(partial) > 10 else "")
            self._problem(
                "sources", f"{noun} read only in part this run, and the rest of it is read next run: {names}"
            )
        self._remember_blocked()
        summary = self._summary(len(due))
        self.store.enqueue("run", summary)
        # Everything else went just before, or waits for the next run.
        flush(self.store, self.api, until=self.summary_by, seqs=self.store.outbox_seqs("run"))
        self._prune()
        return summary

    def _say_waits(self) -> None:
        """Say once a day that what's found waits for the app's next day of writes: every run finds it so."""
        day = self.started.strftime("%Y-%m-%d")
        if self.store.get_meta("waits_said") == day:
            return
        self.store.set_meta("waits_said", day)
        self._problem(
            "api",
            "New jobs wait until 00:00 UTC: today's part of the free database limit for them is used up",
        )

    def _score(self, config: Mapping[str, Any]) -> None:
        score_new(config, self.store, self.api, self.other_by, self._problem)

    def _prune(self) -> None:
        """Every PRUNE_EVERY, drop what's a month old, until PRUNE_UNTIL; stopped part way, the next run
        carries on. It looks over everything stored: done after every run, it ran past the server's time."""
        last = self.store.get_meta("pruned_at")
        if last is not None and self.started - datetime.fromisoformat(last) < PRUNE_EVERY:
            return
        if self.store.prune(self.now(), until=self.clock + PRUNE_UNTIL):
            self.store.set_meta("pruned_at", self.started.isoformat())

    def _still_blocked(self) -> dict[str, str]:
        """The hosts behind a bot check whose rest isn't over, with when it is."""
        held: dict[str, str] = json.loads(self.store.get_meta(_BLOCKED) or "{}")
        now = self.now()
        return {host: until for host, until in held.items() if datetime.fromisoformat(until) > now}

    def _remember_blocked(self) -> None:
        """Rest each host this run found behind a bot check; one resting already keeps its time."""
        until = stamp(self.now() + BLOCKED_REST) or ""
        found = set(self.blocked.values()) - set(self.resting)
        held = {**self.resting, **dict.fromkeys(sorted(found), until)}
        if held or self.store.get_meta(_BLOCKED):
            self.store.set_meta(_BLOCKED, json.dumps(held, sort_keys=True))

    def _ask_until(self, seconds: float, start: bool = False) -> None:
        """Ask nothing of a board after this point of the run's clock."""
        if isinstance(self.http, Http):
            if start:
                self.http.start_run(self.clock + seconds, blocked=self.resting)
            else:
                self.http.stop_asking_at(self.clock + seconds)

    def _send_found(self) -> FlushResult:
        """Send the records waiting of the kinds finding sends, oldest first."""
        seqs = sorted(seq for kind in FOUND for seq in self.store.outbox_seqs(kind))
        return flush(self.store, self.api, until=self.send_by, seqs=seqs)

    def _partial(self, source_id: str) -> bool:
        """Whether this run read the source only in part (its time ran out, or its details budget)."""
        return any(r.source_id == source_id and r.partial and r.error is None for r in self.results)

    def _coverage(self, config: Mapping[str, Any], found_sent: bool) -> None:
        """Every 15 minutes: compare the sources with the GitHub lists, act on the misses, look for where
        broken boards went, and report."""
        last = self.store.get_meta("coverage_at")
        if last is not None and self.started - datetime.fromisoformat(last) < COVERAGE_EVERY:
            return
        if not found_sent:  # it waits behind what the run found
            self._problem(
                "coverage",
                "The comparison with the lists waits for the next run: what this run found isn't sent yet",
            )
            return
        if time.monotonic() > self.other_by:  # due, but its lookups would run past the run's time
            self._problem(
                "coverage", "The comparison with the lists waits for the next run: this run's time ran out"
            )
            return
        try:
            doc = report(self.store, config, self.started)
            doc["missed"], added = act(doc["missed"], config, self.store, self.http, self.started)
            doc["moved"] = moved(config, self.store, self.http, self.started)
            dropped, held = dead(config, self.store, doc["moved"], self.started)
            if dropped:  # left out when empty, so an app from before it still takes the report
                doc["dropped"] = dropped
            for why in held:
                self._problem("coverage", why)
            if added is not None:
                self.store.enqueue("sources", added)
            self.store.enqueue("coverage", doc)
            self.store.set_meta("coverage_at", self.started.isoformat())
        except Exception as error:  # the comparison failing never stops the run
            log.exception("the comparison with the GitHub lists failed")
            self._problem("coverage", f"The comparison with the GitHub lists couldn't be made: {error}")

    def _pick(self, config: Mapping[str, Any], newcomers: bool = False) -> None:
        """Pick company boards for the person whose turn it is, in the time left (scheduler/picks.py); with
        `newcomers`, only for someone never picked for."""
        try:
            until = (
                min(self.other_by, time.monotonic() + NEWCOMER_PICK_SECONDS) if newcomers else self.other_by
            )
            for record in pick(config, self.store, self.started, until, newcomers=newcomers):
                self.store.enqueue("picks", record)
        except Exception as error:  # picking boards failing never stops the run
            log.exception("picking boards failed")
            self._problem("sources", f"Boards couldn't be picked for people: {error}")

    def _follow(self, config: Mapping[str, Any]) -> None:
        """Read the boards of the companies people follow, looking a few up (scheduler/follow_boards.py)."""
        try:
            record = boards_for_follows(config, self.store, self.http, self.started, self.other_by)
            if record is not None:
                self.store.enqueue("sources", record)
        except Exception as error:  # looking boards up failing never stops the run
            log.exception("the boards of followed companies couldn't be looked for")
            self._problem("sources", f"The boards of followed companies couldn't be looked for: {error}")

    def _grow(self, config: Mapping[str, Any]) -> None:
        """Add the boards this run's pages linked to that the catalogue hasn't got, for nobody."""
        try:
            boards = held(self.store, self.boards, self.started)
            record = grown(config, boards, self.started) if boards else None
            if record is not None:
                self.store.enqueue("sources", record)
        except Exception as error:  # growing the catalogue failing never stops the run
            log.exception("the boards found in pages couldn't be added")
            self._problem("sources", f"Boards linked from postings couldn't be added: {error}")

    def _sweep(self, config: Mapping[str, Any]) -> None:
        """Decide the open postings someone has no decision about: left by a run cut short between storing a
        posting and deciding it, or on a source they resumed or added after it was found. Sent a batch at a
        time, so a person just added, who can have thousands, never puts them ahead of a later run's finds."""
        judged = 0
        for user in config["users"]:
            sources = {use["source_id"] for use in user["sources"] if not use["paused"]}
            since = kept_since(user, self.started)
            for posting in self.store.undecided(user["user_id"], sources, since):
                # A person just added can have thousands: the rest are decided next run.
                if time.monotonic() >= self.other_by:
                    log.info("open postings someone has no decision about wait for the next run")
                    return
                source_id = posting.source_id
                baseline = source_id in self.baseline or self._first_check(source_id, self.started)
                record = decide_for_user(
                    user, posting, self.store, self.started, baseline, copies=self.copies
                )
                if record is not None:
                    self._decision(record)
                    judged += 1
                    if judged % MOST == 0 and self._stops():
                        return

    def _stops(self) -> bool:
        """Send what's judged so far, and whether the rest should wait for a later run."""
        return self._send_found().error is not None or self.api.extra_waits

    def _decision(self, record: dict[str, Any]) -> None:
        self.store.enqueue("decision", record)

    def _problem(self, area: str, message: str) -> None:
        if len(self.problems) < 20:
            self.problems.append({"area": area, "message": message[:500]})

    def _config(self) -> dict[str, Any] | None:
        try:
            config = self.api.engine_config(checked=self.store.get_meta("config_digest"))
        except (ApiError, ContractError) as error:
            saved = self.store.get_meta("last_config")
            if saved is None:
                return None
            self._problem("api", f"The app couldn't give its config, so the last one was used: {error}")
            return self._upgraded(json.loads(saved))
        self.store.set_meta("last_config", json.dumps(config))
        self.store.set_meta("config_digest", self.api.config_digest or "")
        return self._upgraded(config)

    def _upgraded(self, config: dict[str, Any]) -> dict[str, Any]:
        """The config with everyone's settings in the terms this engine judges by: the app sends kinds of job
        as they were saved, and a kept config may be an earlier engine's. One person's that can't be read
        leaves out only that person."""
        users: list[dict[str, Any]] = []
        for user in config["users"]:
            try:
                users.append({**user, "settings": upgrade_settings(user["settings"])})
            except (KeyError, TypeError, ValueError) as bad:
                self._problem("api", f"{user['user_id']}'s saved settings couldn't be read: {bad!r}")
        return {**config, "users": users}

    def _rejudge(self, config: Mapping[str, Any]) -> None:
        """Judge again the open postings of anyone whose rules or follows changed, or everyone's when
        jobbot's judging changed; either way without alerts, since they were found before. It stops at
        OTHER_UNTIL, and the next run carries on with the postings not yet judged under the new settings;
        only then is it marked done.
        Its decisions are sent a batch at a time, so at most one batch left unsent goes ahead of a
        later run's finds."""
        recent = None
        judged = 0
        for user in config["users"]:
            user_id = user["user_id"]
            key, meta = settings_key(user), f"settings_key:{user_id}"
            if self.store.get_meta(meta) == key:
                continue
            judged_by, judge_meta = str(decide.JUDGE), f"judge:{user_id}"
            quiet = self.store.get_meta(meta) is not None and self.store.get_meta(judge_meta) != judged_by
            # By id: a month of them with their descriptions is most of the server's memory.
            if recent is None:
                recent = self.store.recent_open(self.started - WINDOW)
            sources = {use["source_id"] for use in user["sources"] if not use["paused"]}
            since = kept_since(user, self.started)
            # One already judged under these settings was judged by a run that stopped part way. Past the
            # person's age limit a posting is cleared from their lists, so it isn't judged.
            left = [
                posting_id
                for posting_id, source_id, found in recent
                if found >= since
                and source_id in sources
                and not self._judged_under(key, user_id, posting_id)
            ]
            for done, posting_id in enumerate(left):
                if time.monotonic() >= self.other_by:
                    log.info("judged %d of %d open postings again; the next run carries on", done, len(left))
                    return
                row = self.store.known(posting_id)
                posting = row.posting() if row is not None else None
                if posting is None or posting.closed_at is not None:  # pruned or closed since
                    continue
                record = decide_for_user(
                    user, posting, self.store, self.started, quiet=quiet, copies=self.copies, changed=True
                )
                if record is not None:
                    self.store.enqueue("decision", record)
                    judged += 1
                    if judged % MOST == 0 and self._stops():
                        return  # the app, the time or the day's writes ran out: a later run judges the rest
            self.store.set_meta(meta, key)
            self.store.set_meta(judge_meta, judged_by)

    def _by_degrees(self, config: Mapping[str, Any]) -> None:
        """Judge again, without alerts, the open postings of the jobs whose degrees a list has just given or
        changed, for the people whose filters go by them: a board's posting is often found before its row. It
        stops at OTHER_UNTIL, and the next run carries on with the rows not done."""
        going = {user["user_id"] for user in config["users"] if goes_by_degrees(user["settings"])}
        if not going:  # someone who picks it later has everything judged again then (_rejudge)
            self.store.degrees_judged()
            return
        judged = 0
        while rows := self.store.degrees_to_judge(DEGREES_EACH):
            done: list[int] = []
            stops = False
            for row in rows:
                if stops or time.monotonic() >= self.other_by:
                    stops = True
                    break
                linked = [posting_id for link in row.links for posting_id in self.copies.linked(link)]
                try:
                    for posting_id in dict.fromkeys([*row.postings, *linked]):
                        changed = self._judge_by_degrees(posting_id, going)
                        judged += changed
                        # Another copy of the job may now be the one shown, or no longer be.
                        for other in self.copies.others(posting_id) if changed else []:
                            judged += self._judge_by_degrees(other, going)
                except Exception:  # one job failing never stops the rest
                    log.exception(
                        "couldn't judge the postings of list row %s by its degrees", row.postings[0]
                    )
                done.append(row.row)
                if judged >= MOST:
                    judged, stops = 0, self._stops()
            self.store.degrees_judged(done)
            if stops:
                return

    def _judge_by_degrees(self, posting_id: str, going: set[str]) -> int:
        """How many of these people's decisions about the posting changed."""
        known = self.store.known(posting_id)
        posting = known.posting() if known is not None else None
        if posting is None or posting.closed_at is not None:
            return 0
        changed = 0
        for user in self.users.get(posting.source_id, []):
            if user["user_id"] in going:
                record = decide_for_user(
                    user, posting, self.store, self.started, copies=self.copies, degrees=True
                )
                if record is not None:
                    self._decision(record)
                    changed += 1
        return changed

    def _describe(self, config: Mapping[str, Any]) -> None:
        """Read the pages of postings stored without a description (PAGE_KINDS), until OTHER_UNTIL, and judge
        each one whose description changed again, without alerts: it was found before, so it isn't news."""
        lists = {source["id"] for source in config["sources"] if source["kind"] in PAGE_KINDS}
        if not lists or time.monotonic() >= self.other_by:
            return
        resting = self.http.resting_hosts() if isinstance(self.http, Http) else frozenset[str]()
        rows = [
            (row, row.posting()) for row in self.store.undescribed(lists, DESCRIBE_EACH, self.now(), resting)
        ]
        kept = [(row, posting) for row, posting in rows if posting is not None]
        texts = describe_all(
            self.http,
            [posting.url for _, posting in kept],
            self.other_by,
            [posting.location for _, posting in kept],
        )
        for (row, posting), text in zip(kept, texts, strict=True):
            if text is None:  # not asked in time: waits for a later run
                continue
            try:
                if isinstance(text, Page):
                    self._described(row, posting, text)
                else:
                    self.store.tried(posting.id, self.now(), PAGE_WAITS)
            except Exception:  # one posting failing never stops the rest
                log.exception("couldn't keep the description of %s", posting.id)

    def _described(self, row: KnownRow, posting: Posting, page: Page) -> None:
        self.boards.extend((kind, org, posting.company) for kind, org in page.boards)
        described = replace(posting, description=with_page(posting.description, page.text))
        if page.country is not None:
            described = replace(described, location=keep_countries(posting.location, [page.country]))
        described = replace(described, content_hash=content_hash(described))
        if described.content_hash != posting.content_hash:
            self.store.enqueue("posting", described.to_record())
            self.store.upsert_known(described, row.listing_hash, row.last_seen_at, row.missing_count)
            for user in self.users.get(posting.source_id, []):
                record = decide_for_user(
                    user, described, self.store, self.started, copies=self.copies, described=True
                )
                if record is not None:
                    self._decision(record)
        if page.empty and len(posting.description) < FULL:
            self.store.tried(posting.id, self.now(), PAGE_WAITS)
        else:
            self.store.described(posting.id, self.now())

    def _judged_under(self, key: str, user_id: str, posting_id: str) -> bool:
        last = self.store.last_decision(user_id, posting_id)
        return last is not None and last.settings_key == key

    def _read(
        self,
        config: Mapping[str, Any],
        sources: list[dict[str, Any]],
        start_by: float | None,
        stop_by: float,
    ) -> None:
        rereads = Rereads()  # the run's share of postings to read again, across all its boards
        with ThreadPoolExecutor(WORKERS) as most, ThreadPoolExecutor(WORKDAY_WORKERS) as workday:
            futures: dict[Future[SourceResult], dict[str, Any]] = {}
            for source in sources:
                at = self.now()
                self.checked[source["id"]] = stamp(at) or ""
                state = self.store.source_state(source["id"])
                if state is None or state.last_ok_at is None:
                    # Kept before it's read, so a run that dies halfway doesn't make the rest news.
                    self.store.set_meta(_FIRST + source["id"], stamp(at) or "")
                    self.baseline.add(source["id"])
                elif self._first_check(source["id"], at):
                    self.baseline.add(source["id"])
                users = self.users.get(source["id"], [])
                reading = (source, users, self.store, self.http, at)
                pool = workday if source["kind"] == "workday" else most
                future = pool.submit(
                    read_source,
                    *reading,
                    start_by=start_by,
                    stop_by=stop_by,
                    rereads=rereads,
                    most=self.most,
                )
                futures[future] = source
            for future in as_completed(futures):
                self._take(config, futures[future], future)

    def _take(
        self, config: Mapping[str, Any], source: Mapping[str, Any], future: Future[SourceResult]
    ) -> None:
        try:
            result = future.result()
        except Exception as error:  # a bug while reading: this source fails, the run goes on
            message = f"jobbot couldn't read it: {type(error).__name__}: {error}"
            self.store.record_check(source["id"], False, message[:500], self.now(), found=0, open_count=0)
            result = SourceResult(source["id"], error=message[:500], broke=is_ours(error))
        if result.later is not None:  # not checked: still due, and read again in a later run
            if result.blocked is not None:  # not failing either, as the app now says
                self.blocked[source["id"]] = result.blocked
                self.store.clear_failures(source["id"])
            self.checked.pop(source["id"], None)
            self.waiting.setdefault(result.later, []).append(source["company"])
            return
        self.results.append(result)
        self.boards.extend(result.boards)
        found = [*result.postings_new, *result.postings_changed]
        changed = {posting.id for posting in result.postings_changed}
        # Another copy of a job may now be the one shown, or no longer be: those are judged again too.
        others: set[str] = set()
        for posting_id in result.closed:
            others.update(self.copies.others(posting_id))
            self.copies.remove(posting_id)
        for posting in found:
            others.update(self.copies.others(posting.id))
            self.copies.add(posting)
            others.update(self.copies.others(posting.id))
        for posting in found:
            self._judge(
                posting,
                posting.source_id in self.baseline,
                left_out=posting.id in result.left_out,
                reopened=posting.id in result.reopened,
                degrees=posting.id in changed and self.store.degrees_wait(posting),
            )
        for posting_id in sorted(others - {posting.id for posting in found}):
            row = self.store.known(posting_id)
            other = row.posting() if row is not None else None
            if other is not None and other.closed_at is None:
                self._judge(other, False, again=True)
        if source["id"] in self.baseline and not (result.error or result.partial or result.unread):
            self.store.set_meta(_FIRST + source["id"], "")

    def _first_check(self, source_id: str, at: datetime) -> bool:
        """Whether an earlier run began this source's first check and it's still going on."""
        began = parse_stamp(self.store.get_meta(_FIRST + source_id) or None)
        return began is not None and at - began < FIRST_CHECK_FOR

    def _judge(
        self,
        posting: Posting,
        baseline: bool,
        again: bool = False,
        left_out: bool = False,
        reopened: bool = False,
        degrees: bool = False,
    ) -> None:
        """`degrees` when a list has just given the posting's job other degrees (_by_degrees)."""
        for user in self.users.get(posting.source_id, []):
            record = decide_for_user(
                user,
                posting,
                self.store,
                self.now(),
                baseline,
                copies=self.copies,
                again=again,
                left_out=left_out,
                reopened=reopened,
                degrees=degrees and goes_by_degrees(user["settings"]),
                started=self.started,
            )
            if record is not None:
                self._decision(record)

    def _summary(self, due: int) -> dict[str, Any]:
        failures: list[dict[str, Any]] = []
        for result in self.results:
            if result.error:
                state = self.store.source_state(result.source_id)
                consecutive = state.consecutive_failures if state else 1
                failures.append(
                    {"source_id": result.source_id, "error": result.error, "consecutive": consecutive}
                )
        return {
            "run_id": self.run_id,
            "engine_version": __version__,
            "started_at": stamp(self.started),
            "finished_at": stamp(self.now()),
            "sources_due": due,
            "sources_ok": sum(1 for r in self.results if r.error is None),
            "failures": failures,
            "blocked": sorted(self.blocked),
            "checked": self.checked,
            "postings_new": sum(len(r.postings_new) for r in self.results),
            "postings_changed": sum(len(r.postings_changed) for r in self.results),
            "postings_closed": sum(len(r.closed) for r in self.results),
            "skipped_other_kinds": sum(r.skipped for r in self.results),
            "skipped_by_person": self._skipped_by_person(),
            "problems": self.problems,
        }

    def _skipped_by_person(self) -> dict[str, Any]:
        """Each person's skips in this run, examples taken a source at a time so no one board fills them."""
        found: dict[str, dict[str, Any]] = {}
        for user_id in sorted({u for r in self.results for u in r.skipped_for}):
            mine = {r.source_id: r.skipped_for[user_id] for r in self.results if user_id in r.skipped_for}
            examples = [e for row in zip_longest(*(s.examples for s in mine.values())) for e in row if e]
            found[user_id] = {
                "by_source": {source_id: s.count for source_id, s in mine.items()},
                "examples": [
                    {"company": c[:300], "title": t[:300], "why": w[:500]} for c, t, w in examples[:EXAMPLES]
                ],
            }
        return found
