"""Company names: how they're compared, and whether a followed company is this posting's company."""

from __future__ import annotations

import json
import re
from functools import cache

from jobbot_engine.schema import data_dir


@cache  # every posting is compared with every followed name, and the same names come back each time
def norm(s: str | None) -> str:
    """Lowercase words separated by single spaces, with all punctuation gone."""
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def key(s: str | None) -> str:
    """The name with nothing but its letters and digits, for comparing two spellings of one company."""
    return norm(s).replace(" ", "")


def follows(follow: str, company: str, org: str) -> bool:
    """Whether a followed company is this posting's company.

    Whole words, never substrings: in the old engine "Ada" fired inside a name like "Nevada Partners".
    A one-word follow matches any word of the company or board name ("Google" in "Google DeepMind"). A
    longer one must be the whole name: "Jane Street" matches "janestreet", not "Street Group".
    """
    wanted = norm(follow)
    if not wanted:
        return False
    for name in (company, org):
        n = norm(name)
        if n and (wanted in n.split() or n.replace(" ", "") == wanted.replace(" ", "")):
            return True
    return False


@cache
def _wanted(follow_list: tuple[str, ...]) -> tuple[frozenset[str], frozenset[str]]:
    """The follows as `follows` compares them: each as words, and with nothing but letters and digits."""
    wanted = [norm(f) for f in follow_list if norm(f)]
    return frozenset(wanted), frozenset(w.replace(" ", "") for w in wanted)


def follows_any(follow_list: tuple[str, ...], company: str, org: str) -> bool:
    """Whether any of these follows is this posting's company, as `follows` says, without comparing each."""
    words, whole = _wanted(follow_list)
    for name in (company, org):
        n = norm(name)
        if n and (not words.isdisjoint(n.split()) or n.replace(" ", "") in whole):
            return True
    return False


@cache
def _endings() -> frozenset[str]:
    """The words companies add to their names ("Inc", "Labs"), from schema/data/company-endings.json."""
    loaded = json.loads((data_dir() / "company-endings.json").read_text(encoding="utf-8"))
    return frozenset(loaded["endings"])


@cache
def bare_key(s: str) -> str:
    """`key` without the endings companies add ("Amazon.com Services LLC" is amazon), kept whole when under
    three letters would be left."""
    words = norm(s).split()
    while len(words) > 1 and words[-1] in _endings():
        words.pop()
    bare = "".join(words)
    return bare if len(bare) >= 3 else key(s)


def same_company(a: str, b: str) -> bool:
    if not key(a) or not key(b):
        return False
    return key(a) == key(b) or bare_key(a) == bare_key(b)


# Sources that hold every company's jobs.
EVERYONES = frozenset({"github_list", "linkedin", "jobbank"})


def is_board_of(follow: str, source_id: str, company: str) -> bool:
    """Whether a source is a followed company's own board, by its account or its name. Narrower than
    `follows`, which a posting alerts by: a board is added for a follow only when it's surely that company's.
    The app decides it the same way (app/src/shared/same-company.ts; schema/fixtures/company-boards.json)."""
    kind, _, org = source_id.partition(":")
    if kind in EVERYONES or not key(follow):
        return False
    return key(org.split("|")[0]) == key(follow) or same_company(follow, company)
