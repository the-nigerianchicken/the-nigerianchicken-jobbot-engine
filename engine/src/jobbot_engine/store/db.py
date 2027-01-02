"""The engine's local state, in SQLite: what it knows, how each source is doing, and what's waiting to send.

Every method that writes is one transaction; a read is one statement, which needs no transaction of its
own and so never waits for a writer. The run reads sources on several threads, so one connection is shared
under a lock, and the database waits up to 5 seconds for another process's write instead of failing. With
the write-ahead log, synchronous NORMAL keeps the database whole through a crash or a power cut while
syncing the disk only at checkpoints, not on every commit.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Collection, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from jobbot_engine.model import Posting, stamp
from jobbot_engine.model import posting_id as id_of
from jobbot_engine.repeats import Copy, copy_from, links, whose_link
from jobbot_engine.schema import contract_digest
from jobbot_engine.store.migrations import migrate
from jobbot_engine.store.outbox import OutboxBatch, OutboxKind, batches, check_record
from jobbot_engine.store.rows import (
    DecisionRow,
    DegreesRow,
    Head,
    KnownRow,
    ListRow,
    NativeRow,
    SkippedRow,
    SourceState,
    must_time,
    time_or_none,
)

# Postings read with their records at once (recent_postings): a few MB of descriptions, never a month's.
_BATCH = 100
# A posting still with its record: one unseen for 30 days has only its ids and hashes (prune).
_KEPT = "EXISTS (SELECT 1 FROM records r WHERE r.posting_id = k.posting_id)"
# A posting's row with its record, which is NULL once pruned.
_WITH_RECORD = "SELECT k.*, r.record_json FROM known k LEFT JOIN records r ON r.posting_id = k.posting_id"

# A posting's row without its record (Head).
_HEAD = f"""SELECT posting_id, source_id, external_id, listing_hash, first_seen_at, last_seen_at, closed_at,
    missing_count, url, ask_after, posted_at, deadline, dated_for IS content_hash AS dated, {_KEPT} AS kept
    FROM known k"""


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._db.execute("PRAGMA busy_timeout = 5000")
        self._write_ahead_log()
        self._db.execute("PRAGMA synchronous = NORMAL")
        with self._lock:
            migrate(self._db)

    def _write_ahead_log(self) -> None:
        """Turn the write-ahead log on. That takes the file for a moment, and SQLite doesn't wait for it, so
        two processes opening a new database at once (the run and the jobs service) try again for 5 s."""
        for _ in range(50):
            try:
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as error:
                if "locked" not in str(error):
                    raise
                time.sleep(0.1)
        self._db.execute("PRAGMA journal_mode = WAL")

    def close(self) -> None:
        self._db.close()

    def pragma(self, name: str) -> Any:
        return self._db.execute(f"PRAGMA {name}").fetchone()[0]

    @contextmanager
    def _tx(self) -> Generator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._db.execute(sql, args).fetchone()
            return row

    def _all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # What's known ---------------------------------------------------------------------------------------

    def known(self, posting_id: str) -> KnownRow | None:
        row = self._one(f"{_WITH_RECORD} WHERE k.posting_id = ?", posting_id)
        return _known(row) if row else None

    def head(self, posting_id: str) -> Head | None:
        """What a check of its board needs to know of a posting, without reading its record."""
        return next(iter(self._heads(self._all(f"{_HEAD} WHERE posting_id = ?", posting_id))), None)

    def _heads(self, rows: list[sqlite3.Row]) -> list[Head]:
        """These rows as heads. The dates of a posting stored before they were kept beside its hashes are
        copied from its record once, now."""
        copied: dict[str, tuple[str | None, str | None]] = {}
        undated = [row["posting_id"] for row in rows if row["kept"] and not row["dated"]]
        for at in range(0, len(undated), _BATCH):
            batch = undated[at : at + _BATCH]
            marks = ",".join("?" * len(batch))
            for row in self._all(
                f"SELECT posting_id, record_json FROM records WHERE posting_id IN ({marks})", *batch
            ):
                record = json.loads(row["record_json"])
                copied[row["posting_id"]] = (record["posted_at"], record["deadline"])
        if copied:
            with self._tx() as db:
                db.executemany(
                    """UPDATE known SET posted_at = ?, deadline = ?, dated_for = content_hash
                    WHERE posting_id = ?""",
                    [(posted, deadline, posting_id) for posting_id, (posted, deadline) in copied.items()],
                )
        return [_head(row, copied.get(row["posting_id"])) for row in rows]

    def upsert_known(
        self, posting: Posting, listing_hash: str, last_seen_at: datetime, missing_count: int = 0
    ) -> None:
        """Store a posting as it now is. When it was first seen never changes once stored."""
        with self._tx() as db:
            db.execute(
                """INSERT INTO known (posting_id, source_id, external_id, listing_hash, content_hash, company,
                    title, location, url, apply_url, first_seen_at, last_seen_at, closed_at, missing_count,
                    posted_at, deadline, dated_for)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (posting_id) DO UPDATE SET
                    listing_hash = excluded.listing_hash, content_hash = excluded.content_hash,
                    company = excluded.company, title = excluded.title, location = excluded.location,
                    url = excluded.url, apply_url = excluded.apply_url, last_seen_at = excluded.last_seen_at,
                    closed_at = excluded.closed_at, missing_count = excluded.missing_count,
                    posted_at = excluded.posted_at, deadline = excluded.deadline,
                    dated_for = excluded.dated_for""",
                (
                    posting.id,
                    posting.source_id,
                    posting.external_id,
                    listing_hash,
                    posting.content_hash,
                    posting.company,
                    posting.title,
                    posting.location,
                    posting.url,
                    posting.apply_url,
                    stamp(posting.first_seen_at),
                    stamp(last_seen_at),
                    stamp(posting.closed_at),
                    missing_count,
                    stamp(posting.posted_at),
                    stamp(posting.deadline),
                    posting.content_hash,
                ),
            )
            db.execute(
                """INSERT INTO records (posting_id, record_json) VALUES (?, ?)
                ON CONFLICT (posting_id) DO UPDATE SET record_json = excluded.record_json""",
                (posting.id, json.dumps(posting.to_record(), ensure_ascii=False)),
            )

    def described(self, posting_id: str, at: datetime | None) -> None:
        """When the posting's page was read for its description; None for not yet."""
        with self._tx() as db:
            db.execute("UPDATE known SET described_at = ? WHERE posting_id = ?", (stamp(at), posting_id))

    def new_page(self, posting_id: str) -> None:
        """The posting has another link: the tries and the wait were its old page's."""
        with self._tx() as db:
            db.execute(
                "UPDATE known SET describe_tries = 0, describe_after = NULL WHERE posting_id = ?",
                (posting_id,),
            )

    def tried(self, posting_id: str, at: datetime, waits: Sequence[timedelta]) -> None:
        """The posting's page was asked and failed, or said nothing: it waits as long as `waits` gives this
        try, behind the others. Once they're used up it's left without a description."""
        with self._tx() as db:
            row = db.execute(
                "SELECT describe_tries FROM known WHERE posting_id = ?", (posting_id,)
            ).fetchone()
            tries: int = row["describe_tries"] if row is not None else 0
            again = at + waits[tries] if tries < len(waits) else None
            db.execute(
                """UPDATE known SET describe_tries = describe_tries + 1, described_at = ?, describe_after = ?
                WHERE posting_id = ?""",
                (stamp(at) if again is None else None, stamp(again), posting_id),
            )

    def undescribed(
        self, source_ids: Iterable[str], most: int, now: datetime, resting: Iterable[str] = ()
    ) -> list[KnownRow]:
        """Up to `most` open postings of these sources whose page hasn't been read yet, the least tried and
        then the newest first. Those tried and still waiting `now` are left out, and
        those on a host `resting` (or a tenant of a platform resting, resting_key) are left for a later run: a
        host turning the run away costs no try, so they'd hold every place."""
        ids = sorted(source_ids)
        hosts = sorted(resting)
        marks = ", ".join("?" * len(ids))
        away = "".join(
            " AND k.url NOT LIKE 'https://' || ? || '/%' AND k.url NOT LIKE 'https://%.' || ? || '/%'"
            for _ in hosts
        )
        rows = self._all(
            f"""{_WITH_RECORD} WHERE k.source_id IN ({marks}) AND k.closed_at IS NULL
                AND r.record_json IS NOT NULL AND k.described_at IS NULL
                AND (k.describe_after IS NULL OR k.describe_after <= ?){away}
            ORDER BY k.describe_tries, k.first_seen_at DESC, k.posting_id LIMIT ?""",
            *ids,
            stamp(now),
            *(host for host in hosts for _ in range(2)),
            most,
        )
        return [_known(row) for row in rows]

    def seen(self, posting_ids: Collection[str], now: datetime) -> None:
        """These postings were on their board just now: no longer missing, and kept from pruning."""
        if not posting_ids:
            return
        with self._tx() as db:
            db.executemany(
                "UPDATE known SET last_seen_at = ?, missing_count = 0 WHERE posting_id = ?",
                [(stamp(now), posting_id) for posting_id in posting_ids],
            )

    def close_known(self, posting_id: str, closed_at: datetime, missing_count: int) -> None:
        """Close a posting whose record was pruned: its id and hashes are all that's left."""
        with self._tx() as db:
            db.execute(
                "UPDATE known SET closed_at = ?, missing_count = ? WHERE posting_id = ?",
                (stamp(closed_at), missing_count, posting_id),
            )

    def undecided(self, user_id: str, source_ids: Iterable[str], since: datetime) -> Iterator[Posting]:
        """Open postings found since `since` on these sources that this person has no decision about."""
        sources = list(source_ids)
        if not sources:
            return
        marks = ", ".join("?" for _ in sources)
        rows = self._all(
            f"""SELECT posting_id FROM known k WHERE closed_at IS NULL AND {_KEPT}
            AND first_seen_at >= ? AND source_id IN ({marks})
            AND NOT EXISTS (SELECT 1 FROM decisions d WHERE d.user_id = ? AND d.posting_id = k.posting_id)
            ORDER BY first_seen_at, posting_id""",
            stamp(since),
            *sources,
            user_id,
        )
        yield from self._records([row["posting_id"] for row in rows])

    def _records(self, ids: list[str]) -> Iterator[Posting]:
        """These postings, in this order, read a batch at a time: a month of them with their descriptions is
        most of the server's memory. One pruned since is left out."""
        for at in range(0, len(ids), _BATCH):
            batch = ids[at : at + _BATCH]
            marks = ",".join("?" * len(batch))
            rows = self._all(
                f"SELECT posting_id, record_json FROM records WHERE posting_id IN ({marks})",
                *batch,
            )
            records = {row["posting_id"]: row["record_json"] for row in rows}
            for posting_id in batch:
                if (record := records.get(posting_id)) is not None:
                    yield Posting.from_record(json.loads(record))

    def set_missing(self, posting_id: str, missing_count: int) -> None:
        """How many checks in a row an open posting has been missing from its board."""
        with self._tx() as db:
            db.execute("UPDATE known SET missing_count = ? WHERE posting_id = ?", (missing_count, posting_id))

    def open_postings(self, source_id: str) -> list[Head]:
        """A board's open postings, with those left under its id in another letter case (known_by_board)."""
        return self._heads(
            self._all(f"{_HEAD} WHERE source_id = ? COLLATE NOCASE AND closed_at IS NULL", source_id)
        )

    def found_open(self, posting_id: str, now: datetime, ask_after: datetime) -> None:
        """An open posting its list dropped is still open on its job's own site, which is asked again after
        `ask_after`. It's seen, so it's kept from pruning; its next miss asks its site at once."""
        with self._tx() as db:
            db.execute(
                """UPDATE known SET last_seen_at = ?, missing_count = 1, ask_after = ?
                WHERE posting_id = ?""",
                (stamp(now), stamp(ask_after), posting_id),
            )

    def ask_again(self, posting_id: str, ask_after: datetime | None, missing_count: int) -> None:
        """When the posting's job site is asked next whether it's still open; None for no more."""
        with self._tx() as db:
            db.execute(
                "UPDATE known SET ask_after = ?, missing_count = ? WHERE posting_id = ?",
                (stamp(ask_after), missing_count, posting_id),
            )

    def closed_to_ask(self, source_id: str, now: datetime, most: int) -> list[Head]:
        """Up to `most` closed postings of this list whose job's own site is still to be asked whether it's
        open and whose deadline isn't past, the newest first."""
        # One stored before its dates were kept beside its hashes has them only once it's read (_heads).
        heads = self._heads(
            self._all(
                f"""{_HEAD} WHERE source_id = ? AND closed_at IS NOT NULL AND ask_after <= ? AND {_KEPT}
                    AND (deadline IS NULL OR deadline > ?)
                ORDER BY first_seen_at DESC, posting_id LIMIT ?""",
                source_id, stamp(now), stamp(now), most,
            )
        )  # fmt: skip
        return [head for head in heads if head.deadline is None or head.deadline > now]

    def open_copies(self) -> list[Copy]:
        """Every open posting still with its record, as the Repeats rule tells copies of a job apart."""
        rows = self._all(
            f"""SELECT posting_id, source_id, first_seen_at, company, title, location, url, apply_url
            FROM known k WHERE closed_at IS NULL AND {_KEPT}"""
        )
        return [copy_from(row) for row in rows]

    def recent_postings(self, since: datetime) -> Iterator[Posting]:
        """Postings seen since `since`, still with their records, oldest first."""
        rows = self._all(
            f"SELECT posting_id FROM known k WHERE last_seen_at >= ? AND {_KEPT} "
            "ORDER BY first_seen_at, posting_id",
            stamp(since),
        )
        yield from self._records([row["posting_id"] for row in rows])

    def recent_natives(self, since: datetime) -> list[NativeRow]:
        """The postings seen since `since` on boards jobbot reads itself, not on the lists, oldest first, with
        only what tells a list's copy of the same job: never their descriptions."""
        rows = self._all(
            f"""SELECT first_seen_at, company, title, url, apply_url
            FROM known k WHERE last_seen_at >= ? AND {_KEPT} AND substr(source_id, 1, 12) != 'github_list:'
            ORDER BY first_seen_at, posting_id""",
            stamp(since),
        )
        return [
            NativeRow(r["company"], r["title"], r["url"], r["apply_url"], must_time(r["first_seen_at"]))
            for r in rows
        ]

    def recent_open(self, since: datetime) -> list[tuple[str, str, datetime]]:
        """The open postings found since `since`, still with their records, newest first: (id, source, when
        found). Newest first, so judging them again that stops part way has judged those read most."""
        rows = self._all(
            f"SELECT posting_id, source_id, first_seen_at FROM known k WHERE first_seen_at >= ? AND {_KEPT} "
            "AND closed_at IS NULL ORDER BY first_seen_at DESC, posting_id",
            stamp(since),
        )
        return [(row["posting_id"], row["source_id"], must_time(row["first_seen_at"])) for row in rows]

    def newest_open(self, since: datetime, most: int) -> list[sqlite3.Row]:
        """The open postings found since `since`, still with their records, at most `most` of them, newest
        first: what a first look judges, without reading a record."""
        return self._all(
            f"""SELECT posting_id, source_id, first_seen_at, company, title, location, url, apply_url
            FROM known k
            WHERE first_seen_at >= ? AND closed_at IS NULL AND {_KEPT}
            ORDER BY first_seen_at DESC, posting_id LIMIT ?""",
            stamp(since),
            most,
        )

    # What was skipped -----------------------------------------------------------------------------------

    def record_skipped(self, rows: Iterable[SkippedRow], since: datetime | None = None) -> None:
        """Keep these skipped listings. One kept since `since` just as it is now isn't written again: a board
        skips the same hundreds of jobs at every check. Of a job listed twice, the last is kept."""
        last = {(r.source_id, r.external_id): r for r in rows}
        values = [(*job, r.company, r.title, r.location, stamp(r.seen_at)) for job, r in last.items()]
        if since is not None:
            kept = self._skipped_as(last.values(), since)
            values = [v for v in values if v[:5] not in kept]
        if not values:
            return
        with self._tx() as db:
            db.executemany("INSERT OR REPLACE INTO skipped VALUES (?, ?, ?, ?, ?, ?)", values)

    def _skipped_as(self, rows: Iterable[SkippedRow], since: datetime) -> set[tuple[str, ...]]:
        """The listings of these kept since `since`: (source, id, company, title, location) as kept."""
        ids: dict[str, list[str]] = {}
        for row in rows:
            ids.setdefault(row.source_id, []).append(row.external_id)
        kept: set[tuple[str, ...]] = set()
        for source_id, its in ids.items():
            for at in range(0, len(its), _BATCH):
                batch = its[at : at + _BATCH]
                marks = ",".join("?" * len(batch))
                found = self._all(
                    f"""SELECT source_id, external_id, company, title, location FROM skipped
                    WHERE source_id = ? AND external_id IN ({marks}) AND seen_at >= ?""",
                    source_id, *batch, stamp(since),
                )  # fmt: skip
                kept.update(tuple(row) for row in found)
        return kept

    def skipped_title(self, source_id: str, external_id: str) -> str | None:
        """The title a job had when everyone's Kind of job last left it out, or None if none did."""
        rows = self._all(
            "SELECT title FROM skipped WHERE source_id = ? AND external_id = ?", source_id, external_id
        )
        return next((str(row["title"]) for row in rows), None)

    def skipped_since(self, since: datetime) -> Iterator[SkippedRow]:
        for row in self._all("SELECT * FROM skipped WHERE seen_at >= ? ORDER BY seen_at", stamp(since)):
            yield SkippedRow(
                row["source_id"], row["external_id"], row["company"], row["title"], row["location"],
                must_time(row["seen_at"]),
            )  # fmt: skip

    def board_jobs(self, source_id: str, since: datetime) -> list[tuple[str, str, str]]:
        """The different jobs (company, title, location) a board had since `since`: those stored and those
        everyone's Kind of job skipped. What board picks judge for each person."""
        rows = self._all(
            """SELECT company, title, location FROM known WHERE source_id = ? AND last_seen_at >= ?
            UNION SELECT company, title, location FROM skipped WHERE source_id = ? AND seen_at >= ?""",
            source_id, stamp(since), source_id, stamp(since),
        )  # fmt: skip
        return [(row["company"], row["title"], row["location"]) for row in rows]

    def open_counts(self) -> dict[str, int]:
        """How many postings each source had open at its last check: a small row each, not the postings."""
        return {row["source_id"]: row["open_count"] for row in self._all("SELECT * FROM source_state")}

    # GitHub-list rows, for the comparison ---------------------------------------------------------------

    def record_list_rows(self, rows: Iterable[ListRow], since: datetime | None = None) -> None:
        """Keep these rows. One kept since `since` just as it is now isn't written again. One with degrees, or
        that had some, waits to have its postings judged (degrees_to_judge) when they or its job change."""
        values = [
            (
                r.source_id,
                r.external_id,
                r.company,
                r.title,
                r.url,
                r.alias,
                stamp(r.posted_at),
                stamp(r.seen_at),
                json.dumps(r.degrees),
                next(iter(links(r.url)), None),
            )
            for r in rows
        ]
        with self._tx() as db:
            db.executemany(
                """INSERT INTO list_rows (source_id, external_id, company, title, url, alias, posted_at,
                    seen_at, degrees, link, to_judge)
                VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?9 != '[]')
                ON CONFLICT DO UPDATE SET company = ?3, title = ?4, url = ?5, alias = ?6, posted_at = ?7,
                    seen_at = ?8, degrees = ?9, link = ?10,
                    to_judge = to_judge OR degrees != ?9
                        OR (?9 != '[]' AND (alias IS NOT ?6 OR link IS NOT ?10)),
                    named_before = CASE WHEN degrees != '[]' AND (alias IS NOT ?6 OR link IS NOT ?10)
                        THEN json_insert(named_before, '$[#]', json_array(alias, link))
                        ELSE named_before END
                WHERE ?11 IS NULL OR seen_at < ?11 OR company != ?3 OR title != ?4 OR url != ?5
                    OR alias IS NOT ?6 OR posted_at IS NOT ?7 OR degrees != ?9 OR link IS NOT ?10""",
                [(*value, stamp(since)) for value in values],
            )

    def list_rows_since(self, since: datetime) -> Iterator[ListRow]:
        """Rows posted (or, without a date, seen) since `since`."""
        rows = self._all(
            "SELECT * FROM list_rows WHERE COALESCE(posted_at, seen_at) >= ? ORDER BY source_id, external_id",
            stamp(since),
        )
        for row in rows:
            yield ListRow(
                row["source_id"], row["external_id"], row["company"], row["title"], row["url"], row["alias"],
                time_or_none(row["posted_at"]), must_time(row["seen_at"]), tuple(json.loads(row["degrees"])),
            )  # fmt: skip

    def listed_degrees(self, posting: Posting) -> frozenset[str]:
        """Every degree the lists say this posting's job takes: on its own row, and on the rows that name it
        on its board or link to the same job."""
        keys = links(posting.url, posting.apply_url)
        rows = self._all(
            f"""SELECT degrees, NULL AS link, company FROM list_rows WHERE source_id = ? AND external_id = ?
            UNION SELECT degrees, NULL, company FROM list_rows WHERE alias = ?
            UNION SELECT degrees, link, company FROM list_rows
            WHERE link IN ({", ".join("?" * len(keys))})""",
            posting.source_id,
            posting.external_id,
            posting.id,
            *keys,
        )
        return frozenset(
            degree
            for row in rows
            if row["link"] is None or whose_link(row["link"], posting.company, row["company"])
            for degree in json.loads(row["degrees"])
        )

    def degrees_to_judge(self, most: int) -> list[DegreesRow]:
        """The list rows whose degrees or job changed since their postings were judged by them."""
        rows = self._all(
            """SELECT rowid, source_id, external_id, alias, link, named_before FROM list_rows
            WHERE to_judge = 1 LIMIT ?""",
            most,
        )
        found: list[DegreesRow] = []
        for r in rows:
            own = id_of("github_list", r["source_id"].partition(":")[2], r["external_id"])
            named = [(r["alias"], r["link"]), *json.loads(r["named_before"])]
            postings = dict.fromkeys([own, *(alias for alias, _ in named if alias)])
            jobs = dict.fromkeys(link for _, link in named if link)
            found.append(DegreesRow(r["rowid"], tuple(postings), tuple(jobs)))
        return found

    def degrees_wait(self, posting: Posting) -> bool:
        """Whether a list row for this posting's job waits in degrees_to_judge."""
        keys = links(posting.url, posting.apply_url)
        return bool(
            self._all(
                f"""SELECT 1 FROM list_rows WHERE to_judge = 1 AND (alias = ?
                    OR (source_id = ? AND external_id = ?) OR link IN ({", ".join("?" * len(keys))}))
                LIMIT 1""",
                posting.id,
                posting.source_id,
                posting.external_id,
                *keys,
            )
        )

    def degrees_judged(self, rows: Iterable[int] | None = None) -> None:
        """These rows' postings, or every row's, need no judging by their degrees until those change."""
        with self._tx() as db:
            if rows is None:
                db.execute("UPDATE list_rows SET to_judge = 0, named_before = '[]' WHERE to_judge = 1")
            else:
                db.executemany(
                    "UPDATE list_rows SET to_judge = 0, named_before = '[]' WHERE rowid = ?",
                    [(row,) for row in rows],
                )

    def list_dates(self, besides: str) -> Iterator[tuple[str, datetime]]:
        """Each link the lists other than `besides` give, with the date that list gives it."""
        rows = self._all(
            "SELECT url, posted_at FROM list_rows WHERE source_id != ? AND posted_at IS NOT NULL", besides
        )
        for row in rows:
            yield row["url"], must_time(row["posted_at"])

    def short_link(self, short: str) -> str | None:
        """Where a short link was found to lead, or None if it hasn't been asked."""
        row = self._one("SELECT link FROM short_links WHERE short = ?", short)
        return None if row is None else str(row["link"])

    def keep_short_link(self, short: str, link: str, at: datetime) -> None:
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO short_links VALUES (?, ?, ?)", (short, link, stamp(at)))

    def used_short_links(self, shorts: Iterable[str], at: datetime, since: datetime | None = None) -> None:
        """Mark the short links a run used, so the ones still listed aren't pruned and asked again. One marked
        since `since` isn't marked again."""
        with self._tx() as db:
            db.executemany(
                "UPDATE short_links SET used_at = ? WHERE short = ? AND used_at < ?",
                [(stamp(at), short, stamp(since or at)) for short in shorts],
            )

    # How each source is doing ---------------------------------------------------------------------------

    def source_state(self, source_id: str) -> SourceState | None:
        row = self._one("SELECT * FROM source_state WHERE source_id = ?", source_id)
        if row is None:
            return None
        return SourceState(
            source_id=row["source_id"],
            last_checked_at=time_or_none(row["last_checked_at"]),
            last_ok_at=time_or_none(row["last_ok_at"]),
            last_found_at=time_or_none(row["last_found_at"]),
            consecutive_failures=row["consecutive_failures"],
            last_error=row["last_error"],
            open_count=row["open_count"],
        )

    def record_check(
        self, source_id: str, ok: bool, error: str | None, now: datetime, found: int, open_count: int
    ) -> None:
        """One check of a source: a success clears its failures, a failure adds one and keeps its count."""
        at = stamp(now)
        with self._tx() as db:
            db.execute("INSERT OR IGNORE INTO source_state (source_id) VALUES (?)", (source_id,))
            if ok:
                db.execute(
                    """UPDATE source_state SET last_checked_at = ?, last_ok_at = ?, consecutive_failures = 0,
                    last_error = NULL, open_count = ?,
                    last_found_at = CASE WHEN ? > 0 THEN ? ELSE last_found_at END
                    WHERE source_id = ?""",
                    (at, at, open_count, found, at, source_id),
                )
            else:
                db.execute(
                    """UPDATE source_state SET last_checked_at = ?, last_error = ?,
                    consecutive_failures = consecutive_failures + 1 WHERE source_id = ?""",
                    (at, error, source_id),
                )

    def clear_failures(self, source_id: str) -> None:
        """A source a bot check kept unread isn't failing: its count starts again, its last read stays."""
        with self._tx() as db:
            db.execute(
                "UPDATE source_state SET consecutive_failures = 0, last_error = NULL WHERE source_id = ?",
                (source_id,),
            )

    # Decisions ----------------------------------------------------------------------------------------------

    def last_decision(self, user_id: str, posting_id: str) -> DecisionRow | None:
        row = self._one("SELECT * FROM decisions WHERE user_id = ? AND posting_id = ?", user_id, posting_id)
        if row is None:
            return None
        return DecisionRow(row["state"], row["rule_id"], row["settings_key"], row["digest"])

    def save_decision(
        self,
        user_id: str,
        posting_id: str,
        state: str,
        rule_id: str | None,
        settings_key: str,
        digest: str,
    ) -> None:
        with self._tx() as db:
            db.execute(
                """INSERT INTO decisions (user_id, posting_id, state, rule_id, settings_key, digest)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (user_id, posting_id) DO UPDATE SET state = excluded.state,
                    rule_id = excluded.rule_id, settings_key = excluded.settings_key,
                    digest = excluded.digest""",
                (user_id, posting_id, state, rule_id, settings_key, digest),
            )

    # Best match ---------------------------------------------------------------------------------------------

    def in_new(self, user_id: str) -> list[sqlite3.Row]:
        """The postings this person's last decision put in New that are still kept: id, content hash,
        company and source."""
        return self._all(
            f"""SELECT k.posting_id, k.content_hash, k.company, k.source_id FROM decisions d
            JOIN known k ON k.posting_id = d.posting_id
            WHERE d.user_id = ? AND d.state = 'new' AND k.closed_at IS NULL AND {_KEPT}
            ORDER BY k.posting_id""",
            user_id,
        )

    def vectors(self, posting_ids: Collection[str]) -> dict[str, tuple[str, bytes]]:
        """The meaning vectors kept for these postings, with the content hash each was made for."""
        found: dict[str, tuple[str, bytes]] = {}
        ids = list(posting_ids)
        for at in range(0, len(ids), _BATCH):
            batch = ids[at : at + _BATCH]
            marks = ",".join("?" * len(batch))
            for row in self._all(
                f"SELECT posting_id, content_hash, vector FROM vectors WHERE posting_id IN ({marks})", *batch
            ):
                found[row["posting_id"]] = (row["content_hash"], row["vector"])
        return found

    def keep_vectors(self, rows: Iterable[tuple[str, str, bytes]]) -> None:
        with self._tx() as db:
            db.executemany(
                """INSERT INTO vectors (posting_id, content_hash, vector) VALUES (?, ?, ?)
                ON CONFLICT (posting_id) DO UPDATE SET content_hash = excluded.content_hash,
                    vector = excluded.vector""",
                list(rows),
            )

    def postings(self, posting_ids: list[str]) -> Iterator[Posting]:
        """These postings, in this order, a batch at a time; one pruned since is left out."""
        return self._records(posting_ids)

    def sent_fits(self, user_id: str) -> dict[str, float]:
        rows = self._all("SELECT posting_id, fit FROM fits WHERE user_id = ?", user_id)
        return {row["posting_id"]: row["fit"] for row in rows}

    def fits_sent(self, user_id: str, fits: Mapping[str, float]) -> None:
        with self._tx() as db:
            db.executemany(
                """INSERT INTO fits (user_id, posting_id, fit) VALUES (?, ?, ?)
                ON CONFLICT (user_id, posting_id) DO UPDATE SET fit = excluded.fit""",
                [(user_id, posting_id, fit) for posting_id, fit in fits.items()],
            )

    # The outbox -----------------------------------------------------------------------------------------

    def enqueue(self, kind: OutboxKind, record: dict[str, Any]) -> None:
        """Keep a record to send. It's checked against its schema now, so a bad one never blocks the rest, and
        noted with the contract it was checked under."""
        check_record(kind, record)
        with self._tx() as db:
            db.execute(
                """INSERT INTO outbox (kind, record_json, created_at, contract)
                VALUES (?, ?, datetime('now'), ?)""",
                (kind, json.dumps(record, ensure_ascii=False), contract_digest()),
            )

    def outbox_batches(self, seqs: Collection[int] | None = None) -> Iterator[OutboxBatch]:
        """The outbox as batches to send, or just the records `seqs` names. A batch is `checked` when every
        record in it was checked under this contract; one with a record queued under another is checked
        again as it's sent."""
        rows = self._all("SELECT seq, kind, record_json, contract FROM outbox ORDER BY seq")
        if seqs is not None:
            wanted = set(seqs)
            rows = [row for row in rows if row["seq"] in wanted]
        current = contract_digest()
        stale = {row["seq"] for row in rows if row["contract"] != current}
        found = batches((row["seq"], row["kind"], json.loads(row["record_json"])) for row in rows)
        return (replace(batch, checked=stale.isdisjoint(batch.seqs)) for batch in found)

    def outbox_seqs(self, kind: OutboxKind) -> list[int]:
        """The records of one kind waiting in the outbox, oldest first."""
        return [row["seq"] for row in self._all("SELECT seq FROM outbox WHERE kind = ? ORDER BY seq", kind)]

    def set_aside(self, seqs: Iterable[int], reason: str) -> None:
        """Move records the app refused out of the outbox, with the reason, so the rest can go."""
        marks = [(seq,) for seq in seqs]
        with self._tx() as db:
            db.executemany(
                """INSERT OR REPLACE INTO set_aside (seq, kind, record_json, reason, set_aside_at)
                SELECT seq, kind, record_json, ?, datetime('now') FROM outbox WHERE seq = ?""",
                [(reason[:1000], seq) for (seq,) in marks],
            )
            db.executemany("DELETE FROM outbox WHERE seq = ?", marks)

    def set_aside_news(self) -> tuple[int, str | None]:
        """How many records were set aside since this was last asked, and the first one's reason; they're
        then reported."""
        with self._tx() as db:
            rows = db.execute("SELECT reason FROM set_aside WHERE reported = 0 ORDER BY seq").fetchall()
            db.execute("UPDATE set_aside SET reported = 1 WHERE reported = 0")
        return len(rows), (rows[0][0] if rows else None)

    def set_aside_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM set_aside")
        return int(row["n"]) if row else 0

    def ack(self, seqs: Iterable[int]) -> None:
        with self._tx() as db:
            db.executemany("DELETE FROM outbox WHERE seq = ?", [(seq,) for seq in seqs])

    # Meta and the run lock ------------------------------------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self._one("SELECT value FROM meta WHERE key = ?", key)
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._tx() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def try_lock(self, owner: str, now: datetime, stale_after: timedelta = timedelta(minutes=5)) -> bool:
        """Take the run lock, unless another owner took it less than `stale_after` ago. The server stops a
        run after 4 minutes (infra/server/units/jobbot-run@.service): a lock 5 minutes old is a dead run."""
        with self._tx() as db:
            row = db.execute("SELECT value FROM meta WHERE key = 'lock'").fetchone()
            if row:
                held = json.loads(row["value"])
                if held["owner"] != owner and now - must_time(held["since"]) < stale_after:
                    return False
            lock = json.dumps({"owner": owner, "since": stamp(now)})
            db.execute("INSERT OR REPLACE INTO meta VALUES ('lock', ?)", (lock,))
            return True

    def unlock(self, owner: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM meta WHERE key = 'lock' AND json_extract(value, '$.owner') = ?", (owner,))

    def prune(self, now: datetime, keep_days: int = 30, until: float | None = None) -> bool:
        """Drop records unseen for `keep_days`, keeping their ids and hashes, which decide novelty. It stops
        at `until` (time.monotonic()), keeping what it did so far, and says whether it finished."""
        cutoff = stamp(now - timedelta(days=keep_days))
        rows = self._all(f"SELECT posting_id FROM known k WHERE last_seen_at < ? AND {_KEPT}", cutoff)
        unseen = [(row["posting_id"],) for row in rows]
        for at in range(0, len(unseen), _BATCH):
            if until is not None and time.monotonic() >= until:
                return False
            with self._tx() as db:
                db.executemany("DELETE FROM records WHERE posting_id = ?", unseen[at : at + _BATCH])
        rest: tuple[tuple[str, tuple[str | None, ...]], ...] = (
            # A vector is kept only while its posting is open in someone's New: 2 KB each.
            (
                """DELETE FROM vectors WHERE posting_id NOT IN (SELECT posting_id FROM records)
                OR posting_id NOT IN (SELECT d.posting_id FROM decisions d JOIN known k USING (posting_id)
                    WHERE d.state = 'new' AND k.closed_at IS NULL)""",
                (),
            ),
            ("DELETE FROM fits WHERE posting_id NOT IN (SELECT posting_id FROM records)", ()),
            ("DELETE FROM skipped WHERE seen_at < ?", (cutoff,)),
            ("DELETE FROM list_rows WHERE seen_at < ?", (cutoff,)),
            ("DELETE FROM short_links WHERE used_at < ?", (cutoff,)),
            ("DELETE FROM set_aside WHERE julianday(set_aside_at) < julianday(?)", (cutoff,)),
        )
        for sql, values in rest:
            if until is not None and time.monotonic() >= until:
                return False
            with self._tx() as db:
                db.execute(sql, values)
        return True


def _head(row: sqlite3.Row, copied: tuple[str | None, str | None] | None) -> Head:
    posted_at, deadline = copied or (row["posted_at"], row["deadline"])
    kept = bool(row["kept"])
    return Head(
        posting_id=row["posting_id"],
        source_id=row["source_id"],
        external_id=row["external_id"],
        listing_hash=row["listing_hash"],
        first_seen_at=must_time(row["first_seen_at"]),
        last_seen_at=must_time(row["last_seen_at"]),
        closed_at=time_or_none(row["closed_at"]),
        missing_count=row["missing_count"],
        kept=kept,
        posted_at=time_or_none(posted_at) if kept else None,
        deadline=time_or_none(deadline) if kept else None,
        url=row["url"],
        ask_after=time_or_none(row["ask_after"]),
    )


def _known(row: sqlite3.Row) -> KnownRow:
    return KnownRow(
        posting_id=row["posting_id"],
        source_id=row["source_id"],
        external_id=row["external_id"],
        listing_hash=row["listing_hash"],
        content_hash=row["content_hash"],
        record_json=row["record_json"],
        first_seen_at=must_time(row["first_seen_at"]),
        last_seen_at=must_time(row["last_seen_at"]),
        closed_at=time_or_none(row["closed_at"]),
        missing_count=row["missing_count"],
        described_at=time_or_none(row["described_at"]),
    )
