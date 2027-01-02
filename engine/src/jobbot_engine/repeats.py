"""Which open postings are the same job, so that a job is shown once (the Repeats rule).

Two open postings are the same job when they have the same company and title, letters only, and name the same
place. Showing a job twice beats hiding another (2026-12-25), so what may be two jobs is: titles that are only
close ("Software Engineer", "Software Engineering"), links that give two different job numbers on one kind of
board or one site, and a board's own two postings, unless both link to one job number. A list writes a place
its own way ("Boulder, CO" for the board's "Boulder, Colorado, United States"), so against its copy naming one
town in common is enough, but a country or a state alone isn't. A list names the company and words the title
its own way too ("Acme Inc.", "Summer 2027 Software Engineer Intern"), so two postings from different sources
that link to the same job (job_link) are that job whatever they call it. So are two rows of one list with the
same job number, since it has a job once for each site its company posts it on (2026-12-24); a board's own
jobs may share one form, so theirs don't count. LinkedIn writes places its own way too, and words titles its
own way ("Intern, Software Developer (Winter 2027)" for a list's "Software Developer Intern"), and links only
to itself, so its copy too must name one town in common, and its title is the same when it has the same
letters, or the same words leaving out those for an internship and its term, unless the two name different
terms or only one says it's an internship. On 2026-11-11 every LinkedIn job a person was shown in New had been
found by another source 0 to 30 days before: LinkedIn shows a reposted job as new. Of a job's copies the one
the person was already shown in a run before keeps its place, so a job seen from a list doesn't come back as
new when its board is added (2026-12-12); after it the board's own comes first, then a list's, then
LinkedIn's, the first found first in each. Each later copy is a repeat of the first one the person is shown,
from their sources and left by their other rules. When that one closes or their rules hide it, the next is
shown.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass

from jobbot_engine.model import Posting, stamp
from jobbot_engine.places import share_a_town
from jobbot_engine.sources.github_list import job_link, job_numbers, own_number, twin_key

_LIST = "github_list:"
_LINKEDIN = "linkedin:"
# The words that say a job is an internship, and when: left out of a title compared with LinkedIn's.
_INTERN = frozenset({"intern", "interns", "internship", "internships", "co", "op", "coop", "student"})
_TERMS = frozenset({"winter", "spring", "summer", "fall", "autumn"})
_YEAR = re.compile(r"(?:19|20)\d\d")


def _letters(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _words(value: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", value.lower())


def whose_link(link: str, company: str, other: str) -> bool:
    """Whether a job_link two companies' postings share is one job's: an iCIMS number is each company's own
    and the company is read from the address, so there the two names must share a word."""
    return not link.startswith("icims|") or not set(_words(company)).isdisjoint(_words(other))


def _other_terms(one: str, other: str) -> bool:
    """Whether two titles name different seasons, or different years ("Summer 2026", "Summer 2027")."""
    words = set(_words(one)), set(_words(other))
    seasons = [w & _TERMS for w in words]
    years = [{y for y in w if _YEAR.fullmatch(y)} for w in words]
    return any(all(named) and named[0].isdisjoint(named[1]) for named in (seasons, years))


@dataclass(frozen=True)
class Copy:
    """What telling one copy of a job from another needs."""

    id: str
    source_id: str
    company: str
    title: str
    location: str
    first_seen: str
    links: tuple[str, ...] = ()  # the jobs its link and apply link name (job_link), if they name one

    @property
    def job(self) -> str:
        return twin_key(self.company, self.title)

    @property
    def worded(self) -> str:
        """Company and the title's words, leaving out those for an internship and its term, in any order."""
        kept = {
            w for w in _words(self.title) if w not in _INTERN and w not in _TERMS and not _YEAR.fullmatch(w)
        }
        return f"{_letters(self.company)}|{' '.join(sorted(kept))}"

    @property
    def intern(self) -> bool:
        """Whether the title says the job is an internship or a co-op."""
        return not _INTERN.isdisjoint(_words(self.title))

    @property
    def listed(self) -> bool:
        return self.source_id.startswith(_LIST)

    @property
    def linkedin(self) -> bool:
        return self.source_id.startswith(_LINKEDIN)

    @property
    def rank(self) -> tuple[int, str, str]:
        return (2 if self.linkedin else 1 if self.listed else 0, self.first_seen, self.id)

    def _shared_numbers(self, other: Copy) -> set[str]:
        """The links of both that give the job's own number."""
        return {link for link in set(self.links) & set(other.links) if own_number(link)}

    def _same_link(self, other: Copy) -> bool:
        """Whether a link of each names the same job. Two rows of one list may share a page of jobs, so theirs
        must give the job's number."""
        shared = set(self.links) & set(other.links)
        if not shared:
            return False  # nearly every pair, so before any words are read
        if self.source_id == other.source_id:
            shared = self._shared_numbers(other) if self.listed else set[str]()
        return any(whose_link(link, self.company, other.company) for link in shared)

    def _other_number(self, other: Copy) -> bool:
        """Whether the links of each give the job a number on the same kind of board or the same site, and
        not the same one. Both may say something more that has a number, as the town's ZIP code."""
        mine, theirs = ([job_numbers(link) for link in copy.links] for copy in (self, other))
        return any(
            where == there and numbers - others and others - numbers
            for where, numbers in mine
            for there, others in theirs
        )

    def _same_town(self, other: Copy) -> bool:
        """Whether a list's or LinkedIn's copy, each with its own way to write a place, is in the same one."""
        same = _letters(self.location) == _letters(other.location)
        return same or share_a_town(self.location, other.location)

    def same_job(self, other: Copy) -> bool:
        apart = self.source_id != other.source_id
        if self._same_link(other):
            return True
        if apart and (self.linkedin or other.linkedin):
            if _other_terms(self.title, other.title) or self.intern != other.intern:
                return False
            titled = self.job == other.job or (self.worded == other.worded and not self.worded.endswith("|"))
            return titled and self._same_town(other)
        if not apart and not self.listed and not self._shared_numbers(other):
            return False  # one board's two postings, each with its own id
        if self.job != other.job or self._other_number(other):
            return False
        if apart and (self.listed or other.listed):
            return self._same_town(other)
        return _letters(self.location) == _letters(other.location)


def links(*urls: str) -> tuple[str, ...]:
    """The jobs these links name (job_link), each once."""
    return tuple(dict.fromkeys(key for key in map(job_link, urls) if key is not None))


def copy_of(posting: Posting) -> Copy:
    return Copy(
        posting.id, posting.source_id, posting.company, posting.title, posting.location,
        stamp(posting.first_seen_at) or "", links(posting.url, posting.apply_url),
    )  # fmt: skip


def copy_from(row: sqlite3.Row) -> Copy:
    """A copy from the store's columns of the same names, without reading its record."""
    return Copy(
        row["posting_id"], row["source_id"], row["company"], row["title"], row["location"],
        row["first_seen_at"], links(row["url"], row["apply_url"]),
    )  # fmt: skip


class Copies:
    """The open postings, by job, by link and by the title's words: kept up to date as a run finds and closes
    postings."""

    def __init__(self, copies: Iterable[Copy] = ()) -> None:
        self._by_job: dict[str, dict[str, Copy]] = {}
        self._by_link: dict[str, dict[str, Copy]] = {}
        self._by_words: dict[str, dict[str, Copy]] = {}
        self._of: dict[str, Copy] = {}
        for found in copies:
            self._put(found)

    def _put(self, found: Copy) -> None:
        self._by_job.setdefault(found.job, {})[found.id] = found
        self._by_words.setdefault(found.worded, {})[found.id] = found
        for link in found.links:
            self._by_link.setdefault(link, {})[found.id] = found
        self._of[found.id] = found

    def add(self, posting: Posting) -> None:
        """A posting as it now is: a closed one is no longer a copy of anything."""
        self.remove(posting.id)
        if posting.closed_at is None:
            self._put(copy_of(posting))

    def remove(self, posting_id: str) -> None:
        found = self._of.pop(posting_id, None)
        if found is None:
            return
        keys = (
            (self._by_job, found.job),
            (self._by_words, found.worded),
            *((self._by_link, link) for link in found.links),
        )
        for index, key in keys:
            del index[key][posting_id]
            if not index[key]:
                del index[key]

    def _near(self, me: Copy) -> Iterator[Copy]:
        """The other open postings with this one's company and title, or one of its links, or, with LinkedIn's
        copy on one side, its title's words, each once."""
        near = dict(self._by_job.get(me.job, {}))
        near.update({i: o for i, o in self._by_words.get(me.worded, {}).items() if me.linkedin or o.linkedin})
        for link in me.links:
            near.update(self._by_link.get(link, {}))
        return (other for other in near.values() if other.id != me.id)

    def linked(self, link: str) -> list[str]:
        """The open postings that link to this job (job_link)."""
        return list(self._by_link.get(link, {}))

    def once(self) -> set[str]:
        """The postings that show each job once: of a job's copies, the one shown first."""
        kept: set[str] = set()
        for copy in sorted(self._of.values(), key=lambda copy: copy.rank):
            if not any(other.id in kept and copy.same_job(other) for other in self._near(copy)):
                kept.add(copy.id)
        return kept

    def others(self, posting_id: str) -> list[str]:
        """The other open postings with this posting's company and title or its link, whose repeat it may be
        or not."""
        me = self._of.get(posting_id)
        return [] if me is None else [other.id for other in self._near(me)]

    def _copies(self, me: Copy, sources: Collection[str]) -> list[Copy]:
        """This job's other copies on the person's sources, the one shown first first. A source is the same
        whatever the letter case of its id: a board stored twice that way was merged into one (migration
        0019), and the copies left under the other id are still that board's."""
        boards = {source_id.lower() for source_id in sources}
        found = [o for o in self._near(me) if o.source_id.lower() in boards and me.same_job(o)]
        return sorted(found, key=lambda other: other.rank)

    def shown_instead(
        self,
        posting: Posting,
        sources: Collection[str],
        shown: Callable[[Copy], bool],
        seen: Callable[[Copy], bool] = lambda copy: False,
    ) -> str | None:
        """Where the job is shown instead, said for the person, when this posting is a repeat; else None.
        `shown` says whether the person's other rules leave a copy shown, and `seen` whether the person was
        shown it in a run before: that copy keeps its place."""
        me = copy_of(posting)

        def place(copy: Copy) -> tuple[bool, tuple[int, str, str]]:
            return (not seen(copy), copy.rank)

        before = (o for o in self._copies(me, sources) if place(o) < place(me) and shown(o))
        first = min(before, key=place, default=None)
        if first is None:
            return None
        if first.source_id.lower() == me.source_id.lower():
            return f"posted more than once by {posting.company}"
        if first.listed:
            return f"also on the {first.source_id.removeprefix(_LIST).title()} list"
        if first.linkedin:
            return "also on LinkedIn"
        return f"also on {first.company}'s own board"

    def found_before(self, posting: Posting, sources: Collection[str], shown: Callable[[Copy], bool]) -> bool:
        """Whether a copy of the job found before this posting is shown to the person: it was news then."""
        me = copy_of(posting)
        return any(other.first_seen < me.first_seen and shown(other) for other in self._copies(me, sources))
