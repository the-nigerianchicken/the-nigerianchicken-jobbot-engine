"""The judge: one posting, one person's rules, one explained outcome.

The rules are a short fixed list (schema/data/rules.json), applied in its order:

1. Job type: a title of no picked type (Full-time is one that says none of the others), or at none of the
   levels picked for its type (Entry level: none of the words above it, and one of the person's roles),
   isn't collected (skipped, never sent).
2. Otherwise the first rule that hides the posting names it (filtered, r_<rule>, with what it matched), and
   every other rule that would have is a note.
3. A job at a company the person follows is judged by their filters for companies they follow: each rule
   they set there in place of the one for all companies, the rest as for all. Until they set any, Old
   postings is 30 days there (schema/data/rules.json, `followed`). A rule for all companies that would
   have hidden a job these spared is a note.

A rule that's off, or has nothing chosen, hides nothing; neither does a place jobbot doesn't recognise or a
job that names no term. A rule that fails shows the posting with a note: an error never hides a job (rule 7).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from functools import cache
from typing import Any, cast

from jobbot_engine import places
from jobbot_engine.model import Posting
from jobbot_engine.rules.alerts import alert_reason
from jobbot_engine.rules.base import Context, Outcome, is_followed
from jobbot_engine.schema import data_dir
from jobbot_engine.terms import term_of
from jobbot_engine.text import clean, first_hit, pattern


@cache
def catalogue() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((data_dir() / "rules.json").read_text(encoding="utf-8"))
    return loaded


@cache
def other_work() -> dict[str, Any]:
    """The titles with a word of a role that are about other work."""
    loaded: dict[str, Any] = json.loads((data_dir() / "other-work.json").read_text(encoding="utf-8"))
    return loaded


# The type a title is when it says none of the others, and the one that a title saying it is alone.
FULL_TIME = "Full-time"
INTERNSHIP = "Internship"

RULE_IDS: tuple[str, ...] = tuple(rule["id"] for rule in catalogue()["rules"])


def name_of(rule: str) -> str:
    return str(next(r["name"] for r in catalogue()["rules"] if r["id"] == rule))


# Said of a posting with no description while he needs sponsorship: there's nothing to read for a refusal,
# which the note once put as "Won't sponsor couldn't be checked" (cleanup list T3).
DOESNT_SAY = "Doesn't say if they sponsor"


def rule_id_of(rule: str) -> str:
    return f"r_{rule}"


def _words(rule: Mapping[str, Any], presets: Mapping[str, Any]) -> list[str]:
    """A rule's words: its chosen presets' words, then the person's own."""
    found: list[str] = []
    for name in rule.get("chosen", []):
        preset: Any = presets.get(name, [])
        found += cast(list[str], preset["words"] if isinstance(preset, dict) else preset)
    return [*found, *rule.get("words", [])]


def _role_words(roles: Mapping[str, Any]) -> list[str]:
    """A person's role words: for each chosen role, the job titles they picked under it, or the role's own
    words when they picked none; then their own words."""
    titles: Mapping[str, list[str]] = roles.get("titles", {})
    presets: Mapping[str, list[str]] = catalogue()["roles"]
    found = [w for name in roles.get("chosen", []) for w in titles.get(name) or presets.get(name, [])]
    return [*found, *roles.get("words", [])]


def _not_of(name: str, title: str) -> str | None:
    """What a title with a word of this role is about instead, as written, or None when it's of the role. It
    names a job of other work ("Account Executive, AI Startups"), or has the role's words only where they
    don't count ("Data Center Technician", "Mobile Mortgage Specialist")."""
    entry = other_work()
    other: Mapping[str, list[str]] = entry["other_jobs"]
    if name in other["roles"]:
        hit = first_hit(other["words"], title)
        if hit is not None and first_hit(other["unless"], title) is None:
            return hit
    not_in = [
        span
        for group in entry["roles_not_in"].get(name, [])
        if (spans := _spans(group["words"], title))
        and first_hit(group["unless"], title) is None
        and (not group["with"] or first_hit(group["with"], title) is not None)
        for span in spans
    ]
    if not not_in:
        return None
    about = None
    for start, end in _spans(catalogue()["roles"][name], title):
        inside = next(((s, e) for s, e in not_in if s <= start and end <= e), None)
        if inside is None:
            return None
        about = about or title[slice(*inside)]
    return about


def _no_role(roles: Mapping[str, Any], title: str) -> str | None:
    """Why a title is of none of a person's roles, or None when it's of one (or they named none). The titles
    they picked under a role and their own words always count."""
    titles: Mapping[str, list[str]] = roles.get("titles", {})
    presets: Mapping[str, list[str]] = catalogue()["roles"]
    if not _role_words(roles) or first_hit(roles.get("words", []), title) is not None:
        return None
    about: str | None = None
    for name in roles.get("chosen", []):
        if first_hit(titles.get(name) or presets.get(name, []), title) is None:
            continue
        other = None if titles.get(name) else _not_of(name, title)
        if other is None:
            return None
        about = about or f"{other} isn't a {name.lower()} job"
    named = [*roles.get("chosen", []), *(["your"] if roles.get("words") else [])]
    return about or f"no {_said(named)} word in the title"


def _picked(roles: Mapping[str, Any], title: str) -> list[tuple[int, int]]:
    """Where the job titles the person picked are in the title: a word of a more senior job inside one
    ("Senior" in their "Senior Project Coordinator") doesn't count. Their own words don't spare one: an
    own "product manager" still leaves "Product Manager, Payments" above entry level."""
    if not roles["on"]:
        return []
    titles: Mapping[str, list[str]] = roles.get("titles", {})
    return _spans([w for name in roles["chosen"] for w in titles.get(name, [])], title)


def _said(names: list[str]) -> str:
    return " or ".join(names) if len(names) < 3 else ", ".join(names[:-1]) + " or " + names[-1]


# Each check answers what hid the posting, or None. It's given every rule, and only asked about one that's on.
Found = tuple[str, ...] | None
Check = Callable[[Posting, Mapping[str, Any], Context], Found]


def _above(level: Mapping[str, Any], title: str, picked: list[tuple[int, int]]) -> str | None:
    """The word of a more senior job in the title, as written: one of the level's words above it, or a
    manager word in a title that doesn't say it's junior ("Associate Product Manager" is entry level). One
    inside a longer title the person picked (`picked`, their "Senior Project Coordinator") doesn't count."""
    hit = _unwanted(level["above"], title, [*_spans(catalogue()["ignore"], title), *picked])
    managers: Mapping[str, Any] | None = level.get("managers")
    if hit is not None or managers is None:
        return hit
    found = [
        (start, end)
        for start, end in _spans(managers["words"], title)
        if not any(s <= start and end <= e and e - s > end - start for s, e in picked)
    ]
    if not found or first_hit(managers["unless"], title) is not None:
        return None
    start, end = min(found)
    return None if _junior_near(managers, title, start, end) else title[start:end]


NEAR = 3  # words that may come between a manager word and the word saying it's junior


def _junior_near(managers: Mapping[str, Any], title: str, start: int, end: int) -> bool:
    """Whether a word saying the job is junior qualifies the manager word at title[start:end]: one of
    `before` just before it ("Associate Product Manager") or of `after` just after it ("Product Manager
    Intern"). Further away it's about something else: "Intern Program Manager" runs the intern program."""

    def apart(text: str) -> int:
        return len(re.findall(r"\w+", text))

    before = any(e <= start and apart(title[e:start]) <= NEAR for _, e in _spans(managers["before"], title))
    after = any(s >= end and apart(title[end:s]) <= NEAR for s, _ in _spans(managers["after"], title))
    return before or after


def _type_words(name: str) -> tuple[list[str], list[str]]:
    """The words that say a job type, and the phrases one of them doesn't count in."""
    preset = catalogue()["kinds"][name]
    given = cast("Mapping[str, list[str]]", preset if isinstance(preset, dict) else {"words": preset})
    return given["words"], given.get("not_in", [])


def types_said(title: str) -> dict[str, str]:
    """The job types a title says, with the word that says each, as written. One that says none is Full-time.
    A word inside a phrase about something else (`not_in`) doesn't count: a Contract Administrator isn't on
    a contract."""
    said: dict[str, str] = {}
    for name in catalogue()["kinds"]:
        words, not_in = _type_words(name)
        if first_hit(words, title) is None:
            continue
        hit = _unwanted(words, title, _spans(not_in, title))
        if hit is not None:
            said[name] = hit
    return said


def _about(name: str, title: str) -> str | None:
    """Why a title with a word of this type still isn't one: it's inside a phrase about something else."""
    hit = first_hit(_type_words(name)[1], title)
    return None if hit is None else f"{hit} isn't a {name.lower()} job"


def _not_at(names: list[str], title: str, roles: Mapping[str, Any]) -> list[str]:
    """Why a title is at none of these levels, or nothing when it's at one: it has a word of the level
    (New grad), or no word of a more senior job and, while Roles is on, one of its words (Entry level)."""
    levels: Mapping[str, Any] = catalogue()["levels"]
    worded = [n for n in names if not (isinstance(levels.get(n), dict) and "above" in levels[n])]
    if first_hit(_words({"chosen": worded}, levels), title) is not None:
        return []
    why = [f"no {_said(worded)} word in the title"] if worded else []
    no_role = _no_role(roles, title) if roles["on"] else None
    for name in names:
        if name in worded:
            continue
        hit = _above(levels[name], title, _picked(roles, title))
        if hit is not None:
            why.append(f"{hit} is above {name.lower()}")
        elif no_role is not None:
            why.append(no_role)
        else:
            return []
    return why


def _kind(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    """A title is collected when it's of a picked type (Full-time when it says none) and, where that type has
    levels picked, at one of them. One that says Internship comes only with Internship, whatever else it
    says. The person's own words bring any title."""
    rule, roles, title = rules["kind"], rules["roles"], posting.title
    kinds: Mapping[str, Any] = catalogue()["kinds"]
    picked = [n for n in kinds if n in rule["chosen"]]
    if not picked and not rule["words"]:
        return None
    if first_hit(rule["words"], title) is not None:
        return None
    said = types_said(title)
    if INTERNSHIP in said:
        said = {INTERNSHIP: said[INTERNSHIP]}
    of = [n for n in (said or {FULL_TIME: ""}) if n in picked]
    if not of and said:
        name, word = next(iter(said.items()))
        return (f"{word} in the title, and {name} isn't picked",)
    if not of:
        about = next((h for n in picked if (h := _about(n, title)) is not None), None)
        if about is not None:
            return (about,)
        return (f"no {_said([*picked, *(['your'] if rule['words'] else [])])} word in the title",)
    levels: Mapping[str, list[str]] = rule.get("levels", {})
    why: list[str] = []
    for name in of:
        missed = _not_at(levels.get(name, []), title, roles) if levels.get(name) else []
        if not missed:
            return None
        why += missed
    return (", and ".join(dict.fromkeys(why)),)


def _companies(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    hit = first_hit(rules["companies"]["words"], posting.company)
    return None if hit is None else (hit,)


def _spans(words: list[str], text: str) -> list[tuple[int, int]]:
    low = text.lower()
    return [
        (m.start(), m.end())
        for w in words
        if (c := clean(w)) not in ("", "*")
        for m in pattern(c).finditer(low)
    ]


def _unwanted(words: list[str], title: str, wanted: list[tuple[int, int]]) -> str | None:
    """The first of `words` in the title, as written, not inside a strictly longer wanted span."""
    for start, end in _spans(words, title):
        if not any(s <= start and end <= e and e - s > end - start for s, e in wanted):
            return title[start:end]
    return None


def _ruled_out(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    """A ruled-out word counts unless it sits inside a strictly longer phrase the person wants (a role word)
    or the catalogue names ("staff" in "Member of Technical Staff"). The same phrase on both lists still
    hides: it was ruled out. A preset with `unless` words doesn't hide a title that has one of them. One with
    `degrees` also goes by the degrees the GitHub lists give the job (_needs)."""
    rule, roles, title = rules["ruled_out"], rules["roles"], posting.title
    wanted = _spans(catalogue()["ignore"], title)
    if roles["on"]:
        wanted += _spans(_role_words(roles), title)
    presets: Mapping[str, Any] = catalogue()["ruled_out"]
    for preset in [*(presets[n] for n in rule["chosen"] if n in presets), {"words": rule["words"]}]:
        listed = context.degrees(posting) if "degrees" in preset else frozenset[str]()
        if not listed.isdisjoint(preset.get("lower", [])):
            continue
        unless = preset.get("unless", [])
        spared = bool(unless) and first_hit(unless, title) is not None
        hit = None if spared else _unwanted(preset["words"], title, wanted) or _needs(preset, listed, posting)
        if hit is not None:
            return (hit,)
    return None


def _needs(preset: Mapping[str, Any], listed: frozenset[str], posting: Posting) -> str | None:
    """The degrees the job needs, when the lists give only ones the preset hides. One they give any other
    value, or none, is unclear, and one whose description names a bachelor's or undergraduates takes them:
    of 147 such jobs read on 2026-12-23, 5 did."""
    if not listed or not listed.issubset(preset["degrees"]):
        return None
    if first_hit(preset["open_to"], posting.description) is not None:
        return None
    return f"needs {_said([d for d in preset['degrees'] if d in listed])}"


def goes_by_degrees(settings: Mapping[str, Any]) -> bool:
    """Whether any of the person's filters goes by the degrees the lists give a job."""
    presets: Mapping[str, Any] = catalogue()["ruled_out"]
    rules = [settings["rules"]["ruled_out"], followed_rules(settings).get("ruled_out")]
    return any(
        rule["on"] and any("degrees" in presets.get(name, {}) for name in rule["chosen"])
        for rule in rules
        if rule is not None
    )


def _roles(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    why = _no_role(rules["roles"], posting.title)
    return None if why is None else (why,)


def _places(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    rule = rules["places"]
    wanted = places.expand(rule["chosen"])
    found = places.countries_in(posting.location)
    if not wanted or not found or set(found) & wanted:
        return None
    if rule["remote"] and (posting.remote or places.is_remote(posting.location)):
        return None
    return tuple(found)


def _terms(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    rule = rules["terms"]
    named = term_of(" ".join(posting.terms)) or term_of(posting.title, posting.description)
    if not named or not set(named) <= set(rule.get("removed", [])):
        return None
    return tuple(named)


def _sponsorship(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    if not context.details.get("needs_sponsorship_outside_home"):
        return None
    home = places.home_country(str(context.details.get("home_country") or ""))
    if home is not None and home in places.countries_in(posting.location):
        return None
    hit = first_hit([*catalogue()["sponsorship"], *rules["sponsorship"]["words"]], posting.description)
    return None if hit is None else (hit,)


def _age(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    if posting.posted_at is None:
        return None
    days = max(0, (posting.first_seen_at - posting.posted_at).days)
    return (f"{days} days old when found",) if days >= rules["age"]["days"] else None


def _repeats(posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    return None if context.shown_instead is None else (context.shown_instead,)


CHECKS: dict[str, Check] = {
    "kind": _kind,
    "companies": _companies,
    "ruled_out": _ruled_out,
    "roles": _roles,
    "places": _places,
    "terms": _terms,
    "sponsorship": _sponsorship,
    "age": _age,
    "repeats": _repeats,
}


FOLLOWED_NOTE = "Your filters for companies you follow"


def followed_rules(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The person's filters for companies they follow: the rules they set there, by rule. A rule left out is
    as for all companies; until they set any, the catalogue's (Old postings at 30 days)."""
    own: Mapping[str, Any] | None = settings.get("followed_rules")
    return dict(catalogue()["followed"] if own is None else own)


def rules_for(settings: Mapping[str, Any], followed: bool) -> dict[str, Any]:
    """The rules a job is judged by: for a job at a company the person follows, their filters for those."""
    return {**settings["rules"], **(followed_rules(settings) if followed else {})}


def _silent_on_sponsorship(posting: Posting, rules: Mapping[str, Any], context: Context) -> bool:
    """Whether Visa sponsorship applies to this posting but it has no description to read."""
    try:
        return (
            bool(rules["sponsorship"]["on"])
            and bool(context.details.get("needs_sponsorship_outside_home"))
            and not (posting.description or "").strip()
            and places.home_country(str(context.details.get("home_country") or ""))
            not in places.countries_in(posting.location)
        )
    except Exception:  # a note only: one that can't be worked out says nothing
        return False


def _check(rule_id: str, posting: Posting, rules: Mapping[str, Any], context: Context) -> Found:
    return CHECKS[rule_id](posting, rules, context) if rules[rule_id]["on"] else None


def _spared(rule_id: str, posting: Posting, everyone: Mapping[str, Any], context: Context) -> Found:
    """What the rule for all companies would have hidden a followed company's job for: only a note, so
    one that fails says nothing."""
    try:
        return _check(rule_id, posting, everyone, context)
    except Exception:
        return None


def _judge(posting: Posting, settings: Mapping[str, Any], context: Context) -> Outcome:
    everyone = settings["rules"]
    own = followed_rules(settings) if is_followed(posting, context.follows) else {}
    rules = {**everyone, **own}
    hidden: list[tuple[str, tuple[str, ...]]] = []
    notes: list[str] = []
    for rule_id in RULE_IDS:
        try:
            found = _check(rule_id, posting, rules, context)
        except Exception:  # one rule failing never stops the others, or hides the posting
            notes.append(f"{name_of(rule_id)} couldn't be checked")
            continue
        spared = _spared(rule_id, posting, everyone, context) if rule_id in own and found is None else None
        if spared is not None:
            notes.append(
                f"{name_of(rule_id)} would hide it ({', '.join(spared)}), but not at companies you follow"
            )
        if found is None:
            continue
        if rule_id == "kind":
            return Outcome("skipped", rule_id_of(rule_id), name_of(rule_id), found, (), None)
        hidden.append((rule_id, found))
    if _silent_on_sponsorship(posting, rules, context):
        notes.append(DOESNT_SAY)
    if not hidden:
        return Outcome("new", None, None, (), tuple(notes), None)
    (rule_id, found), others = hidden[0], hidden[1:]
    notes = [*([FOLLOWED_NOTE] if own else []), *notes, *(f"Also hidden by {name_of(o)}" for o, _ in others)]
    return Outcome("filtered", rule_id_of(rule_id), name_of(rule_id), found, tuple(notes), None)


def evaluate(posting: Posting, settings: Mapping[str, Any], context: Context) -> Outcome:
    """The posting's outcome under the person's rules, with why it alerts when it does."""
    outcome = _judge(posting, settings, context)
    reason = alert_reason(posting, outcome, settings, context.follows)
    return replace(outcome, alert_reason=reason) if reason else outcome


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NO_CONTEXT = Context(now=_EPOCH, details={}, follows=())


def searches(settings: Mapping[str, Any]) -> list[str]:
    """What a person wants a board that only answers searches searched for, besides internships: when Job type
    takes any other type, their roles' search words and their own role words."""
    rules = settings["rules"]
    kind, roles = rules["kind"], rules["roles"]
    if not (kind["on"] and roles["on"] and any(n in catalogue()["levelled"] for n in kind["chosen"])):
        return []
    return role_words(settings)


def searched_kinds(settings: Mapping[str, Any]) -> set[str]:
    """What a board searched by role (LinkedIn) puts beside each role word, by name: a type at any level is
    searched as itself; one narrowed to levels as entry level, which Full-time's search finds for the
    others too; and Any (the role word alone) with Job type off."""
    kind = settings["rules"]["kind"]
    if not kind["on"]:
        return {"Any"}
    levels: Mapping[str, list[str]] = kind.get("levels", {})
    leveled = bool(levels.get(FULL_TIME)) and FULL_TIME in kind["chosen"]
    found = {n for n in kind["chosen"] if not (levels.get(n) and (leveled or n == FULL_TIME))}
    return found | ({"Entry level"} if leveled else set())


def role_words(settings: Mapping[str, Any]) -> list[str]:
    """A person's roles' search words and their own role words, whatever their job type: what a board
    searched by role (LinkedIn) is searched for. A role they picked job titles under is searched for those
    titles: "project coordinator" finds coordinators where "project" finds mostly managers."""
    roles = settings["rules"]["roles"]
    if not roles["on"]:
        return []
    named: Mapping[str, list[str]] = catalogue()["searches"]
    titles: Mapping[str, list[str]] = roles.get("titles", {})
    words = [w for name in roles["chosen"] for w in titles.get(name) or named.get(name, [])]
    words += [clean(w.replace("*", " ")) for w in roles["words"]]
    return list(dict.fromkeys(w for w in words if w))


def collects(title: str, settings: Mapping[str, Any], followed: bool = False) -> bool:
    """Whether a posting with this title is collected at all: Job type doesn't skip it."""
    return skip_reason(title, settings, followed) is None


def skip_reason(title: str, settings: Mapping[str, Any], followed: bool = False) -> str | None:
    """Why Job type doesn't collect a posting with this title, or None when it does. `followed`: the job is
    at a company the person follows, so their Job type for those counts."""
    rules = rules_for(settings, followed)
    if not rules["kind"]["on"]:
        return None
    probe = Posting(
        id="0" * 16, source_id="", external_id="", company="", title=title, location="", url="", apply_url="",
        posted_at=None, deadline=None, remote=False, terms=(), description="", first_seen_at=_EPOCH,
        closed_at=None, content_hash="",
    )  # fmt: skip
    try:
        found = _kind(probe, rules, _NO_CONTEXT)
    except Exception:  # a failing rule never keeps a job from being collected
        return None
    return None if found is None else found[0]
