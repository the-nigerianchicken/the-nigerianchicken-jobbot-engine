"""The local database's tables, built up one migration at a time.

`PRAGMA user_version` holds how many migrations have run. A migration is never edited once released: a change
is a new migration at the end.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from jobbot_engine.places import countries_in
from jobbot_engine.sources.github_list import job_link

MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        # Every posting the engine has stored. The ids and hashes stay for good, since they decide whether a
        # listing is new; the record itself is dropped after 30 days unseen.
        """CREATE TABLE known (
            posting_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            external_id TEXT NOT NULL,
            listing_hash TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            record_json TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            closed_at TEXT,
            missing_count INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX known_by_source ON known (source_id, closed_at)",
        "CREATE INDEX known_by_last_seen ON known (last_seen_at)",
        # Listings no one's kinds of role keep: not sent, but kept a while for previews of wider kinds.
        """CREATE TABLE skipped (
            source_id TEXT NOT NULL,
            external_id TEXT NOT NULL,
            company TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (source_id, external_id)
        )""",
        "CREATE INDEX skipped_by_seen ON skipped (seen_at)",
        """CREATE TABLE source_state (
            source_id TEXT PRIMARY KEY,
            last_checked_at TEXT,
            last_ok_at TEXT,
            last_found_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            open_count INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE decisions (
            user_id TEXT NOT NULL,
            posting_id TEXT NOT NULL,
            state TEXT NOT NULL,
            rule_id TEXT,
            settings_key TEXT NOT NULL,
            PRIMARY KEY (user_id, posting_id)
        )""",
        """CREATE TABLE verdicts (
            posting_id TEXT NOT NULL,
            details_key TEXT NOT NULL,
            ok INTEGER,
            aspect TEXT,
            why TEXT,
            judged_at TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (posting_id, details_key)
        )""",
        # What's waiting to reach the app, in the order it must arrive.
        """CREATE TABLE outbox (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            record_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    ),
    (
        # The GitHub-list rows someone's kinds of role collect, including the ones left out because jobbot
        # reads their job on its own board: the comparison with the lists counts both.
        """CREATE TABLE list_rows (
            source_id TEXT NOT NULL,
            external_id TEXT NOT NULL,
            company TEXT NOT NULL,
            title TEXT NOT NULL,
            url TEXT NOT NULL,
            alias TEXT,
            posted_at TEXT,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (source_id, external_id)
        )""",
        "CREATE INDEX list_rows_by_seen ON list_rows (seen_at)",
    ),
    (
        # The contract each queued record was checked under (schema.contract_digest): one queued by an
        # earlier release is checked again before it's sent.
        "ALTER TABLE outbox ADD COLUMN contract TEXT",
    ),
    (
        # Whether a posting's text has a word the eligibility check is asked about (screen/triggers.py),
        # noted as it's stored. NULL for a posting stored before, which is searched when it's needed.
        "ALTER TABLE known ADD COLUMN has_trigger INTEGER",
    ),
    (
        # Outbox records the app refused, kept 30 days with its reason so they can be looked at; the next
        # run names them in its problems, and marks them reported.
        """CREATE TABLE set_aside (
            seq INTEGER PRIMARY KEY,
            kind TEXT NOT NULL,
            record_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            set_aside_at TEXT NOT NULL,
            reported INTEGER NOT NULL DEFAULT 0
        )""",
    ),
    (
        # A digest of the decision last sent (its state, rule, values, notes and tags), so a change in any of
        # them is sent. NULL for a decision stored before, which is sent again once.
        "ALTER TABLE decisions ADD COLUMN digest TEXT",
    ),
    (
        # Each person's tags for a posting as last read (rules/tags.py's read_tags), and a digest of what they
        # were read from, so judging again after a change of what's hidden doesn't read them again.
        """CREATE TABLE tags (
            user_id TEXT NOT NULL,
            posting_id TEXT NOT NULL,
            basis TEXT NOT NULL,
            tags_json TEXT NOT NULL,
            PRIMARY KEY (user_id, posting_id)
        )""",
        "CREATE INDEX tags_by_posting ON tags (posting_id)",
    ),
    (
        # What the app holds for the decision as last sent (scheduler/decide.py's counted_form), which the tag
        # counts are counted from. NULL until one is sent, or for a decision stored before, judged again once.
        "ALTER TABLE decisions ADD COLUMN counted TEXT",
    ),
    (
        # Plain rules in place of tags and the eligibility check (decision record 0020): what was kept for
        # them goes, with any tag counts still waiting to send, which the app no longer takes.
        "DROP TABLE tags",
        "DROP TABLE verdicts",
        "ALTER TABLE decisions DROP COLUMN counted",
        "ALTER TABLE known DROP COLUMN has_trigger",
        "DELETE FROM meta WHERE key = 'trigger_words'",
        "DELETE FROM outbox WHERE kind = 'tag_counts'",
        "DELETE FROM set_aside WHERE kind = 'tag_counts'",
        # A decision queued before carries its tags, which the app no longer takes: it goes without them.
        "UPDATE outbox SET record_json = json_remove(record_json, '$.tags') WHERE kind = 'decision'",
    ),
    (
        # When a GitHub-list posting's page was read for its description (sources/describe.py). NULL until
        # it's tried: the postings stored before are described later, a few each run. A page that keeps
        # failing is counted, so it waits behind the others and is given up on at last.
        "ALTER TABLE known ADD COLUMN described_at TEXT",
        "ALTER TABLE known ADD COLUMN describe_tries INTEGER NOT NULL DEFAULT 0",
    ),
    (
        # Where a list's short links lead (sources/github_list.py SHORT_LINK_HOSTS), asked once each, and
        # when a run last used one: a link no longer listed goes with the list's other old rows.
        """CREATE TABLE short_links (
            short TEXT PRIMARY KEY,
            link TEXT NOT NULL,
            used_at TEXT NOT NULL
        )""",
    ),
    (
        # Fitzii pages were read before jobbot knew where they keep the description (sources/describe.py):
        # the open ones that came without one, or with only the list's sponsorship line, are read again.
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND record_json IS NOT NULL
            AND json_extract(record_json, '$.description') IN (
                '', 'Sponsorship: Does Not Offer Sponsorship', 'Sponsorship: U.S. Citizenship is Required')
            AND (json_extract(record_json, '$.url') LIKE 'https://fitzii.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://www.fitzii.com/%')""",
    ),
    (
        # The same for TikTok, ByteDance, Lever's apply pages, amazon.jobs and SuccessFactors career sites
        # (sources/describe.py), which came without a description until jobbot knew where each keeps it.
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND record_json IS NOT NULL
            AND json_extract(record_json, '$.description') IN (
                '', 'Sponsorship: Does Not Offer Sponsorship', 'Sponsorship: U.S. Citizenship is Required')
            AND (json_extract(record_json, '$.url') LIKE 'https://lifeattiktok.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://jobs.bytedance.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://joinbytedance.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://jobs.lever.co/%'
                OR json_extract(record_json, '$.url') LIKE 'https://jobs.eu.lever.co/%'
                OR json_extract(record_json, '$.url') LIKE 'https://amazon.jobs/%'
                OR json_extract(record_json, '$.url') LIKE 'https://www.amazon.jobs/%'
                OR json_extract(record_json, '$.url') LIKE 'https://%ats=successfactors%')""",
    ),
    (
        # The Simplify list gave NVIDIA's Santa Clara jobs "Canada", which only the job's own Workday record
        # corrects (places.keep_countries). The open Workday list postings that may name a country alone,
        # those giving several places or one without a comma, are read again with their record.
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND record_json IS NOT NULL AND source_id LIKE 'github\\_list:%' ESCAPE '\\'
            AND (json_extract(record_json, '$.url') LIKE 'https://%.myworkdayjobs.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://%.myworkdaysite.com/%')
            AND (json_extract(record_json, '$.location') LIKE '%;%'
                OR json_extract(record_json, '$.location') NOT LIKE '%,%')""",
    ),
    (
        # Tesla, Rippling, Greenhouse's embedded pages, Apple, Microsoft and LinkedIn: the list postings that
        # came without a description before jobbot knew how to read each one's (sources/describe.py).
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND record_json IS NOT NULL
            AND json_extract(record_json, '$.description') IN (
                '', 'Sponsorship: Does Not Offer Sponsorship', 'Sponsorship: U.S. Citizenship is Required')
            AND (json_extract(record_json, '$.url') LIKE 'https://tesla.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://www.tesla.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://ats.rippling.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://boards.greenhouse.io/embed/%'
                OR json_extract(record_json, '$.url') LIKE 'https://jobs.apple.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://apply.careers.microsoft.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://%linkedin.com/jobs/view/%')""",
    ),
    (
        # A board stored twice under ids differing only in letter case was merged into one (the app's
        # migration 0019): the open postings left under the other id are found with the board's own.
        "CREATE INDEX IF NOT EXISTS known_by_board ON known (source_id COLLATE NOCASE, closed_at)",
    ),
    (
        # Workday boards' places that name no country ("Getafe Area") now get the one each job's record gives
        # (sources/workday.py): the open ones are read again, with their record. About 2,650 on 2026-11-16.
        """UPDATE known SET listing_hash = ''
        WHERE closed_at IS NULL AND record_json IS NOT NULL AND source_id LIKE 'workday:%'
            AND names_no_country(json_extract(record_json, '$.location'))""",
    ),
    (
        # Dover, UltiPro, BambooHR, Shopify, Paylocity and Jobvite: the open postings that came without a
        # description before jobbot knew where each site keeps it (sources/describe.py). 2026-11-20.
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND record_json IS NOT NULL
            AND json_extract(record_json, '$.description') IN (
                '', 'Sponsorship: Does Not Offer Sponsorship', 'Sponsorship: U.S. Citizenship is Required')
            AND (json_extract(record_json, '$.url') LIKE 'https://jobs.dover.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://app.dover.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://recruiting%.ultipro.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://%.bamboohr.com/careers/%'
                OR json_extract(record_json, '$.url') LIKE 'https://www.shopify.com/careers/%'
                OR json_extract(record_json, '$.url') LIKE 'https://recruiting.paylocity.com/%'
                OR json_extract(record_json, '$.url') LIKE 'https://jobs.jobvite.com/%')""",
    ),
    (
        # Each posting's record goes to a table of its own, and what the run looks over every posting for
        # (who, what, where and its links) stays beside its dates. Kept in the same row, a month of
        # descriptions was read on every look, and on the server, with its little memory, each look waited
        # minutes on the disk: runs never finished (2026-11-21).
        "CREATE TABLE records (posting_id TEXT PRIMARY KEY, record_json TEXT NOT NULL)",
        """INSERT INTO records (posting_id, record_json)
        SELECT posting_id, record_json FROM known WHERE record_json IS NOT NULL""",
        """CREATE TABLE known_apart (
            posting_id TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            external_id TEXT NOT NULL,
            listing_hash TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            company TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            apply_url TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            closed_at TEXT,
            missing_count INTEGER NOT NULL DEFAULT 0,
            described_at TEXT,
            describe_tries INTEGER NOT NULL DEFAULT 0
        )""",
        """INSERT INTO known_apart
        SELECT posting_id, source_id, external_id, listing_hash, content_hash,
            coalesce(json_extract(record_json, '$.company'), ''),
            coalesce(json_extract(record_json, '$.title'), ''),
            coalesce(json_extract(record_json, '$.location'), ''),
            coalesce(json_extract(record_json, '$.url'), ''),
            coalesce(json_extract(record_json, '$.apply_url'), ''),
            first_seen_at, last_seen_at, closed_at, missing_count, described_at, describe_tries
        FROM known""",
        "DROP TABLE known",
        "ALTER TABLE known_apart RENAME TO known",
        "CREATE INDEX known_by_source ON known (source_id, closed_at)",
        "CREATE INDEX known_by_last_seen ON known (last_seen_at)",
        "CREATE INDEX known_by_board ON known (source_id COLLATE NOCASE, closed_at)",
    ),
    (
        # Workday's bot check turned away about 2 in 5 asks, each counted as a try, so list postings on
        # Workday were left without a description, and with the list's country when it gave one alone; a
        # company's page holding a Greenhouse job had none either (sources/describe.py). 2026-11-29.
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND described_at IS NOT NULL
            AND (url LIKE 'https://%.myworkdayjobs.com/%' OR url LIKE 'https://%.myworkdaysite.com/%'
                OR url LIKE '%gh_jid=%')
            AND posting_id IN (
                SELECT posting_id FROM records WHERE json_extract(record_json, '$.description') IN (
                    '', 'Sponsorship: Does Not Offer Sponsorship',
                    'Sponsorship: U.S. Citizenship is Required'))""",
    ),
    (
        # Netflix's search stopped sending descriptions, so its postings were kept with their title for one;
        # each job's own record still has it (sources/netflix.py). The open ones are read again. 2026-11-30.
        "UPDATE known SET listing_hash = '' WHERE closed_at IS NULL AND source_id LIKE 'netflix:%'",
    ),
    (
        # Best match (scheduler/fit.py): each posting's meaning vector, as 384 16-bit numbers, made for the
        # content it had; and the fit last sent for each posting in someone's New. 2026-12-13.
        """CREATE TABLE vectors (
            posting_id TEXT PRIMARY KEY,
            content_hash TEXT NOT NULL,
            vector BLOB NOT NULL
        )""",
        """CREATE TABLE fits (
            user_id TEXT NOT NULL,
            posting_id TEXT NOT NULL,
            fit REAL NOT NULL,
            PRIMARY KEY (user_id, posting_id)
        )""",
    ),
    (
        # The two dates of a posting that a check of its board reads, beside its hashes, so no check reads its
        # record. `dated_for` is the content hash of the record they were copied from: NULL for a posting
        # stored before, and no longer the row's own once an earlier release, which doesn't know these
        # columns, changed the posting. Those are copied as each is next looked at (store/db.py _heads):
        # copying them all at once would outlast a run.
        "ALTER TABLE known ADD COLUMN posted_at TEXT",
        "ALTER TABLE known ADD COLUMN deadline TEXT",
        "ALTER TABLE known ADD COLUMN dated_for TEXT",
        # What's in someone's New, which Best match asks every run: a few thousand of all the decisions.
        "CREATE INDEX decisions_new ON decisions (user_id, posting_id) WHERE state = 'new'",
    ),
    (
        # A Workday job in several places kept only its first (sources/workday.py). Its board's list says
        # "2 Locations" and nothing more, so the open ones it says that of are read again, at most
        # scheduler/read.py RUN_REREADS a run: about 4,500 on 2026-12-20, each sent to the app again.
        """UPDATE known SET listing_hash = ''
        WHERE closed_at IS NULL AND source_id LIKE 'workday:%'
        AND listed_in_places(listing_hash, title, url)""",
    ),
    (
        # TikTok's and SuccessFactors's newer pages, Comeet, Dayforce, JazzHR, Yello, Avature, and Oracle on a
        # company's own address: the open postings that came without a description before jobbot knew where
        # each keeps it (sources/describe.py). Meta's had one without its responsibilities and qualifications,
        # so all of those are read again. About 600 on 2026-12-22, 40 a run (scheduler/run.py DESCRIBE_EACH).
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND described_at IS NOT NULL
            AND url LIKE 'https://www.metacareers.com/%'""",
        """UPDATE known SET described_at = NULL, describe_tries = 0
        WHERE closed_at IS NULL AND described_at IS NOT NULL
            AND (url LIKE 'https://lifeattiktok.com/%' OR url LIKE '%ats=successfactors%'
                OR url LIKE 'https://jobs.dayforcehcm.com/%' OR url LIKE 'https://www.comeet.com/%'
                OR url LIKE 'https://%.applytojob.com/%' OR url LIKE 'https://%.yello.co/%'
                OR url LIKE 'https://%.avature.net/%' OR url LIKE 'https://%.oraclecloud.com/%')
            AND posting_id IN (
                SELECT posting_id FROM records WHERE json_extract(record_json, '$.description') IN (
                    '', 'Sponsorship: Does Not Offer Sponsorship',
                    'Sponsorship: U.S. Citizenship is Required'))""",
    ),
    (
        # When a list's posting has its job's own site asked whether it's still open (scheduler/read.py). The
        # lists drop a row for other reasons than the job closing, such as retiring it as a duplicate, and
        # jobbot closed those by mistake (16 of 100 sampled on Workday). So the site is asked about
        # every one closed so far that still has its record: about 3,000 on 2026-12-23, ASK_CLOSED a list and
        # run.
        "ALTER TABLE known ADD COLUMN ask_after TEXT",
        """CREATE INDEX known_to_ask ON known (source_id, ask_after)
        WHERE closed_at IS NOT NULL AND ask_after IS NOT NULL""",
        """UPDATE known SET ask_after = closed_at, missing_count = 1
        WHERE closed_at IS NOT NULL AND source_id LIKE 'github_list:%'
            AND posting_id IN (SELECT posting_id FROM records)
            AND (deadline IS NULL OR deadline > closed_at)""",
    ),
    (
        # The degrees a list says a job takes, for the Graduate degree filter, and its link's job (job_link),
        # so its posting on a board finds them. The next reading of each list fills them in, and rows with
        # degrees wait, `to_judge`, for their postings to be judged by them (scheduler/run.py).
        "ALTER TABLE list_rows ADD COLUMN degrees TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE list_rows ADD COLUMN link TEXT",
        "ALTER TABLE list_rows ADD COLUMN to_judge INTEGER NOT NULL DEFAULT 0",
        # The jobs a row with degrees named before, [[alias, link], ...], to be judged without them.
        "ALTER TABLE list_rows ADD COLUMN named_before TEXT NOT NULL DEFAULT '[]'",
        "CREATE INDEX list_rows_by_alias ON list_rows (alias)",
        "CREATE INDEX list_rows_by_link ON list_rows (link)",
        "CREATE INDEX list_rows_to_judge ON list_rows (to_judge) WHERE to_judge = 1",
    ),
    (
        # A job is known by the number its board gives it (link_key, 2026-12-30), so the links kept before are
        # made again: a row its list no longer has isn't read again, and its job would lose its degrees. The
        # rows needn't wait to be judged, as every open posting is judged again (decide.JUDGE 14).
        "UPDATE list_rows SET link = job_of(url) WHERE link IS NOT job_of(url)",
    ),
    (
        # When a posting whose page failed or said nothing is asked for again (sources/describe.py
        # PAGE_WAITS). Before, a page saying nothing was final, and a failing one was given up on within the
        # hour, so an outage left its postings blank for good. The open ones without a description are asked
        # again, over the next 4 days so what they say is sent to the app a little at a time. The sites that
        # refuse jobbot, and LinkedIn, are left alone.
        "ALTER TABLE known ADD COLUMN describe_after TEXT",
        # Tries counted runs then, 5 minutes apart: those still being tried start over.
        "UPDATE known SET describe_tries = 0 WHERE described_at IS NULL AND describe_tries > 0",
        """UPDATE known SET described_at = NULL, describe_tries = 0, describe_after =
            strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+' || abs(random() % 5760) || ' minutes')
        WHERE closed_at IS NULL AND described_at IS NOT NULL
            AND (source_id LIKE 'github\\_list:%' ESCAPE '\\' OR source_id LIKE 'jobbank:%'
                OR source_id LIKE 'microsoft:%' OR source_id LIKE 'shopify:%')
            AND url NOT LIKE '%linkedin.com/%' AND url NOT LIKE '%tesla.com/%'
            AND url NOT LIKE '%.clearcompany.com/%' AND url NOT LIKE 'https://ats.rippling.com/%'
            AND url NOT LIKE '%paycor.com/%' AND url NOT LIKE '%citadel%.com/%'
            AND posting_id IN (
                SELECT posting_id FROM records WHERE json_extract(record_json, '$.description') IN (
                    '', 'Sponsorship: Does Not Offer Sponsorship',
                    'Sponsorship: U.S. Citizenship is Required'))""",
    ),
)


def _names_no_country(place: str | None) -> bool:
    return not countries_in(place or "")


# The most places a Workday list's "N Locations" is looked for with: lists said 2 to 4 of nearly all.
_MOST_PLACES = 40


def _listed_in_places(hashed: str, title: str, url: str) -> bool:
    """Whether a Workday job's list said "N Locations" of it: its listing hash is the one such a list gives
    (model.listing_hash of sources/workday.py _listing, which has no date and no terms). Built from the
    hash's text in two halves, as ~45,000 open postings are each tried 39 times."""
    start = hashlib.sha256((json.dumps([title], ensure_ascii=False)[:-1] + ', "').encode())
    end = (' Locations", ' + json.dumps(url, ensure_ascii=False) + ", null, []]").encode()
    for n in range(2, _MOST_PLACES + 1):
        whole = start.copy()
        whole.update(str(n).encode() + end)
        if whole.hexdigest() == hashed:
            return True
    return False


def _compact(db: sqlite3.Connection) -> None:
    """Give back the space migrations left free when that's over a quarter of the file: moving the records
    out of known left the old table's 330 MB, and staging gzips and uploads the whole file after every run,
    freed pages and all. The write-ahead log, which then holds the whole file once more, is emptied after."""
    if db.execute("PRAGMA freelist_count").fetchone()[0] * 4 > db.execute("PRAGMA page_count").fetchone()[0]:
        db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def migrate(db: sqlite3.Connection) -> None:
    """Run the migrations this database hasn't had yet, each in its own transaction.

    Which migrations are done is read inside each one's write transaction, so two processes opening a new
    database at once (the run and the jobs service) don't both run the same one.
    """
    db.create_function("names_no_country", 1, _names_no_country, deterministic=True)
    db.create_function("listed_in_places", 3, _listed_in_places, deterministic=True)
    db.create_function("job_of", 1, job_link, deterministic=True)
    ran = False
    while True:
        db.execute("BEGIN IMMEDIATE")
        try:
            done: int = db.execute("PRAGMA user_version").fetchone()[0]
            if done >= len(MIGRATIONS):
                db.execute("COMMIT")
                if ran:
                    _compact(db)
                return
            ran = True
            for statement in MIGRATIONS[done]:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {done + 1}")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        db.execute("COMMIT")
