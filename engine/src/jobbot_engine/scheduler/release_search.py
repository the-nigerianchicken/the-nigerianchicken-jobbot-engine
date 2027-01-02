"""The search a release makes on staging before production takes it (decision record 0023).

It reads the same few boards every time, at least one per reader, whatever is due, and takes at most MOST_EACH
postings of each. They're found into a memory made for this search, so nothing counts as known already: every
search finds, judges and sends, and nothing it finds alerts or closes anything. Staging's kept state is opened
too, so its changes of shape are tried on real data; jobs people queued are answered from it, and it goes back
only when the search worked.

Its exit says how it went, and infra/actions/run.sh puts it in words. 1 and 2 are Python's and argparse's own,
so none of these is one. An outside site that gives nothing never fails it alone: its kind is written to
`unanswered`, beside the state, for the run's page to name.
"""

from __future__ import annotations

import gzip
import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from jobbot_engine.api_client.client import ApiClient, ApiError, FlushResult, flush
from jobbot_engine.model import SourceKind, stamp
from jobbot_engine.scheduler.jobs import serve
from jobbot_engine.scheduler.on_github import FINISHED, JOBS_GRACE_SECONDS, NOT_KEPT
from jobbot_engine.scheduler.read import SourceResult
from jobbot_engine.scheduler.run import LISTS_UNTIL, _Run  # pyright: ignore[reportPrivateUsage]
from jobbot_engine.sources.http import Http
from jobbot_engine.store.db import Store

log = logging.getLogger(__name__)

CODE_FAILED, NOT_STORED, NO_ROOM, NOTHING_FOUND, TOO_FEW_ANSWERED = 4, 5, 6, 7, 8
NO_CONFIG, NO_STATE = 10, 11
_FROM_THE_APP = {NO_STATE, NO_CONFIG, NOT_STORED, NOT_KEPT}  # what the app not answering ends in
_LATE = 409  # another run kept its state first (api_client.keep_state)
# The postings taken of each board: enough to see its details read and judged, few enough to spare the
# account's 100,000 writes a day.
MOST_EACH = 5
# Sooner than a run's 100 and 130 s: ship waits for this, and LinkedIn reads until just before the second.
START_BY = 50.0
STOP_BY = 75.0


@dataclass(frozen=True)
class Board:
    kind: SourceKind
    org: str
    company: str
    url: str

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.org}"

    def source(self, now: datetime) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "org": self.org,
            "company": self.company,
            "url": self.url,
            "added_at": stamp(now),
            "added_by": "import",
            "status": "unknown",
            "failing_since": None,
            "last_error": None,
        }


# At least one per reader (a test holds it to that), and two where many companies share one, so a company
# leaving its board doesn't leave the reader untried.
BOARDS: tuple[Board, ...] = (
    Board("greenhouse", "waymo", "Waymo", "https://boards.greenhouse.io/waymo"),
    Board("greenhouse", "rocketlab", "Rocket Lab", "https://boards.greenhouse.io/rocketlab"),
    Board("lever", "palantir", "Palantir", "https://jobs.lever.co/palantir"),
    Board("lever", "zoox", "Zoox", "https://jobs.lever.co/zoox"),
    Board("ashby", "skydio", "Skydio", "https://jobs.ashbyhq.com/skydio"),
    Board("ashby", "etched", "Etched", "https://jobs.ashbyhq.com/etched"),
    Board("workable", "infleqtion", "Infleqtion", "https://apply.workable.com/infleqtion"),
    Board("workable", "tarte-inc", "tarte cosmetics", "https://apply.workable.com/tarte-inc"),
    Board(
        "workday",
        "nvidia|wd5.myworkdayjobs.com|NVIDIAExternalCareerSite",
        "NVIDIA",
        "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite",
    ),
    Board("workday", "ag|wd3.myworkdayjobs.com|Airbus", "Airbus", "https://ag.wd3.myworkdayjobs.com/Airbus"),
    Board("amazon", "amazon", "Amazon", "https://www.amazon.jobs/en/search"),
    Board("apple", "apple", "Apple", "https://jobs.apple.com/en-us/search"),
    Board("google", "google", "Google", "https://www.google.com/about/careers/applications/jobs/results"),
    Board("microsoft", "microsoft", "Microsoft", "https://apply.careers.microsoft.com/careers"),
    Board("shopify", "shopify", "Shopify", "https://www.shopify.com/careers"),
    Board("uber", "uber", "Uber", "https://www.uber.com/us/en/careers/list/"),
    Board("netflix", "netflix", "Netflix", "https://explore.jobs.netflix.net/careers"),
    Board("ibm", "ibm", "IBM", "https://www.ibm.com/careers/search"),
    Board(
        "github_list",
        "simplify",
        "Simplify",
        "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    ),
    Board("jobbank", "canada", "Job Bank", "https://www.jobbank.gc.ca/jobsearch/jobsearch"),
    Board("linkedin", "jobs", "LinkedIn", "https://www.linkedin.com/jobs/search"),
)


def _kind(result: SourceResult) -> str:
    return result.source_id.split(":", 1)[0]


def run(new_api: Callable[[], ApiClient], path: Path, now: Callable[[], datetime]) -> int:
    try:
        api = new_api()
        status = _run(api, new_api, path, now)
    except Exception:  # whatever it is, it's ours: the release stops, and the log says what
        log.exception("the release's search failed")
        return CODE_FAILED
    # Whatever the limit held back, even the state or the config, it's the limit that is said and not a fault.
    if api.held and status in _FROM_THE_APP:
        log.error("today's free limit held the search back (it would have been exit %d)", status)
        return NO_ROOM
    return status


def _run(api: ApiClient, new_api: Callable[[], ApiClient], path: Path, now: Callable[[], datetime]) -> int:
    try:
        fetched = api.fetch_state()
    except ApiError as error:
        log.error("the engine's state couldn't be fetched, so there's no search: %s", error)
        return NO_STATE
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_name("release-search.db")
    for db in (path, fresh):
        for suffix in ("", "-wal", "-shm"):
            db.with_name(db.name + suffix).unlink(missing_ok=True)
    if fetched is not None:
        path.write_bytes(gzip.decompress(fetched[0]))
    kept = Store(path)
    stop = threading.Event()
    # The jobs get their own client: one requests session isn't shared between threads.
    jobs = threading.Thread(target=serve, args=(new_api(), kept, Http(), now), kwargs={"stop": stop})
    jobs.start()
    try:
        status = _search(api, fresh, now, path.with_name("unanswered"))
    finally:
        stop.set()
        jobs.join(JOBS_GRACE_SECONDS)
        kept.pragma("wal_checkpoint(TRUNCATE)")
        kept.close()
    if status != FINISHED:
        return status
    try:
        api.keep_state(gzip.compress(path.read_bytes(), compresslevel=6), fetched[1] if fetched else None)
    except ApiError as error:
        if error.status == _LATE:  # a job's run, going beside this one: its state is the newer
            log.info("another run kept its state first, so this one's isn't needed")
            return FINISHED
        log.error("the state wasn't kept: %s", error)
        return NOT_KEPT
    return FINISHED


def _search(api: ApiClient, path: Path, now: Callable[[], datetime], unanswered: Path) -> int:
    store, http = Store(path), Http()
    try:
        search = _Search(api, store, http, now, now(), str(uuid.uuid4()))
        if search.go() is None:
            return NO_CONFIG
        unanswered.write_text(", ".join(search.unanswered()), encoding="utf-8")
        return search.outcome()
    finally:
        store.close()
        http.close()


class _Search(_Run):
    """A run's reading, judging and sending, of BOARDS for everyone, and none of what a run does besides."""

    most = MOST_EACH
    sent: FlushResult
    unsent = False  # the summary, which goes last

    def go(self) -> dict[str, Any] | None:
        config = self._config()
        if config is None:
            log.error("the search can't start: the app gave no config")
            return None
        self.start_by, self.stop_by = self.clock + START_BY, self.clock + STOP_BY
        sources = [board.source(self.started) for board in BOARDS]
        # Judged for everyone, whether or not they read the board: nothing here waits on who added what.
        self.users = {source["id"]: config["users"] for source in sources}
        self.sent = self._add_missing(sources, {source["id"] for source in config["sources"]})
        if self.sent.error is None:
            boards = [source for source in sources if source["kind"] != "github_list"]
            self._read(config, boards, self.start_by, self.stop_by)
            self._ask_until(LISTS_UNTIL)
            lists = [source for source in sources if source["kind"] == "github_list"]
            self._read(config, lists, None, time.monotonic() + STOP_BY)
            self.sent = self._send_found()
        for result in self.results:
            how = result.error or f"{result.listed} listed, {result.crashed} crashed"
            log.info("%s: %s", result.source_id, how)
        for why, companies in self.waiting.items():
            log.warning("unread (%s): %s", why, ", ".join(companies))
        summary = self._summary(len(sources))
        self.store.enqueue("run", summary)
        flush(self.store, self.api, until=self.summary_by, seqs=self.store.outbox_seqs("run"))
        self.unsent = bool(self.store.outbox_seqs("run"))
        log.info("found %d postings on %d of %d boards", self._kept(), summary["sources_ok"], len(sources))
        return summary

    def _add_missing(self, sources: list[dict[str, Any]], known: set[str]) -> FlushResult:
        """The app takes postings only from boards it has: those it hasn't are added first, for nobody."""
        missing = [source for source in sources if source["id"] not in known]
        if missing:
            try:
                self.api.add_sources({"sources": missing, "user_sources": []})
            except ApiError as error:
                return FlushResult(0, str(error))
        return FlushResult(0, None)

    def _kept(self) -> int:
        return sum(len(r.postings_new) + len(r.postings_changed) for r in self.results)

    def unanswered(self) -> list[str]:
        """The kinds none of whose boards gave anything. Kinds only: this is named on a public page. One that
        answered with no listings is among them: its site may have changed, or our reader broken."""
        gave = {_kind(r) for r in self.results if r.error is None and r.listed}
        return sorted({board.kind for board in BOARDS} - gave)

    def _reads_nothing(self) -> bool:
        """Whether two companies' boards of one kind answered with nothing: that's our reader, not them."""
        empty = Counter(_kind(r) for r in self.results if r.error is None and not r.listed)
        return any(count > 1 and kind in self.unanswered() for kind, count in empty.items())

    def _crashed(self) -> bool:
        """Whether our code failed on a board: reading it, or on every posting it took. One odd listing among
        good ones is a run's everyday (CLAUDE.md, rule 7)."""
        return any(
            r.broke or (r.crashed and not r.postings_new and not r.postings_changed) for r in self.results
        )

    def outcome(self) -> int:
        if self._crashed():
            return CODE_FAILED
        if self.sent.error or self.sent.set_aside or self.unsent:
            log.error("the app didn't store it all: %s", self.sent.error or "it refused some of it")
            return NOT_STORED
        if self._reads_nothing():
            log.error("every board of a kind answered, and none of them listed anything")
            return NOTHING_FOUND
        kinds = {board.kind for board in BOARDS}
        if len(self.unanswered()) * 2 > len(kinds):
            return TOO_FEW_ANSWERED
        return FINISHED if self._kept() else NOTHING_FOUND
