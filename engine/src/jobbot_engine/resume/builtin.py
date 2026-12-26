"""The kit every account has: a person's own facts from Your profile, set in the app's template.

Every account sends profile.json (a profile record, schema/profile.json) and PIPELINE.md (its rules, the app's
defaults until the person edits them), and kit_for makes the rest of the kit from them, in the form make.py
reads: profile.yaml from the facts, the built-in class and checker beside this file, the app's default look,
and how a page is filled. It's made again for each job, so what a person changes in Your profile is in their
next resume. An account whose kit has its own profile.yaml (tools/resume_kit.py) sends that, left as it is.

Someone who moved their own kit's facts into Your profile (tools/import_old.py kit-profile) sends their
class, checker and limits too, and those win over the built-in ones. Their page.yaml says how their page is
set beyond the facts:
  latex        documentclass, geometry and skills_table_open, in place of the built-in ones
  header       {latex, of}: the page's header as they set it, for as long as the details it prints are the
               ones it was set from (mark); once they change them in Your profile, it's set from there
  education    the same, for their schools
  order        the ids of their roles as the page lists them; one added since goes by its dates
  experiences  {id: facts}, and projects: what an entry says that Your profile has no field for, such as
               another name of the company (company_*)
  facts        the same, for the whole person
               (what Your profile says itself wins over all three, so an edit there is always read)
  kept         what the old kit said that nothing on the page or in the AI's reading used; nothing reads it

A person starting out has less to say than a page holds, so this kit lets a page end early and asks for only
what the facts support, and shows more projects when there are few roles.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from typing import Any, cast

import yaml

from jobbot_engine.resume import look

FILES = Path(__file__).parent / "kit"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# A contact line longer than this names its links by their site instead of spelling them out.
CONTACT = 95

# How a person's own page is set beyond their facts, and their old facts as they were, kept for a way back.
PAGE = "page.yaml"
BEFORE = "profile.yaml.before"
# What the header and the schools print, by the part of Your profile it comes from.
PRINTED = {
    "about": ("name", "email", "phone", "location", "linkedin", "github", "website"),
    "education": ("school", "degree", "field", "minor", "start", "end", "gpa", "honors", "coursework"),
}

# A line break a row starting with a bracket or a star isn't read as part of.
BREAK = " \\\\\\relax\n"

Entry = dict[str, Any]


def _tex(text: object) -> str:
    """Text a person typed, as LaTeX that prints it as written, asterisks and all."""
    out = str(text or "").replace("\\", "\0")
    for c in "&%$#_{}":
        out = out.replace(c, "\\" + c)
    out = out.replace("~", "\\textasciitilde{}").replace("^", "\\textasciicircum{}")
    return " ".join(out.replace("\0", "\\textbackslash{}").split())


def _month(value: object) -> str:
    year, _, month = str(value or "").partition("-")
    return f"{MONTHS[int(month) - 1]} {year}" if month else year


def _dates(entry: Entry) -> str:
    """When it was: "May 2025 -- Present", one month alone, or nothing when no date is given."""
    start, end = _month(entry.get("start")), _month(entry.get("end"))
    end = "Present" if entry.get("current") else end
    return " -- ".join(dict.fromkeys(x for x in (start, end) if x))


def _newest(entries: list[Entry]) -> list[Entry]:
    """Newest first: what's still going on, then by when it ended; undated last, in the person's order."""

    def when(e: Entry) -> tuple[str, str]:
        start = str(e.get("start") or "")
        return ("9999" if e.get("current") else str(e.get("end") or "") or start), start

    return sorted(entries, key=when, reverse=True)


def _places(location: object) -> list[str]:
    """A place as it's written and each part of it that names one: "Northport, ON" and Northport."""
    said = str(location or "").strip()
    return [x for x in dict.fromkeys([said, *(p.strip() for p in said.split(","))]) if len(x) > 3]


def _given(entry: Entry, *keys: str) -> Entry:
    """The keys of an entry that say something."""
    return {k: entry[k] for k in keys if entry.get(k)}


def _href(link: str) -> str:
    link = link.strip()
    return link if re.match(r"https?://", link) else f"https://{link}"


def _url(link: str) -> str:
    """A link as \\href takes it."""
    return re.sub(r"([%#&])", r"\\\1", re.sub(r"[{}\\\s]", "", link))


def _bare(link: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", link.strip()).rstrip("/")


def _header(about: Entry) -> str:
    links = [(site, str(about.get(site.lower()) or "")) for site in ("LinkedIn", "GitHub", "Website")]
    links = [(site, link) for site, link in links if link.strip()]
    plainly = [str(about.get(k) or "").strip() for k in ("location", "phone", "email")]
    written = [x for x in plainly if x] + [_bare(link) for _, link in links]
    spelled = sum(len(x) + 4 for x in written) <= CONTACT
    parts = [_tex(x) for x in plainly[:2] if x]
    if plainly[2]:
        parts.append(f"\\href{{{_url('mailto:' + plainly[2])}}}{{{_tex(plainly[2])}}}")
    parts += [f"\\href{{{_url(_href(x))}}}{{{_tex(_bare(x) if spelled else site)}}}" for site, x in links]
    return f"\\name{{{_tex(about.get('name'))}}}\n\\address{{{' \\\\ '.join(parts)}}}"


def _school(e: Entry) -> str:
    degree = ", ".join(_tex(e[k]) for k in ("degree", "field") if e.get(k))
    head = f"\\textbf{{{degree}}}, {_tex(e['school'])}" if degree else f"\\textbf{{{_tex(e['school'])}}}"
    dates = _dates(e)
    rows = [f"{head} \\hfill {{{dates}}}" if dates else head]
    facts = [f"Minor in {_tex(e['minor'])}"] if e.get("minor") else []
    facts += [f"GPA \\textbf{{{_tex(e['gpa'])}}}"] if e.get("gpa") else []
    facts += [_tex(e["honors"])] if e.get("honors") else []
    rows += [", ".join(facts)] if facts else []
    courses = ""
    for course in cast(list[str], e.get("coursework") or []):
        if len(courses) + len(course) > 85:
            break
        courses += f"{', ' if courses else ''}{_tex(course)}"
    rows += [f"Coursework: {courses}"] if courses else []
    return BREAK.join(rows)


def _section(title: str, rows: list[str]) -> str:
    return f"\\begin{{rSection}}{{{title}}}\n" + BREAK.join(rows) + "\n\\end{rSection}"


def _extras(profile: Entry) -> dict[str, dict[str, str]]:
    """The sections a resume may add, set from the person's own entries: each with when it belongs."""

    def rows(key: str, name: str, *after: str) -> list[str]:
        out: list[str] = []
        for e in sorted(_items(profile, key), key=lambda x: str(x.get("date") or ""), reverse=True)[:3]:
            said = "".join(f", {_tex(e[k])}" for k in after if e.get(k))
            date = f" \\hfill {_month(e.get('date'))}" if e.get("date") else ""
            out.append(f"\\textbf{{{_tex(e[name])}}}{said}{date}")
        return out

    levels = [
        f"{_tex(e['language'])}" + (f" ({e['level']})" if e.get("level") else "")
        for e in _items(profile, "languages")
    ]
    found = {
        "publications": ("Publications", rows("publications", "title", "venue"), "research or writing"),
        "awards": ("Awards", rows("awards", "name", "issuer"), "achievement, or the person has few roles"),
        "certifications": (
            "Certifications",
            rows("certifications", "name", "issuer"),
            "a certification the person holds",
        ),
        "languages": (
            "Languages",
            [", ".join(levels)] if len(levels) > 1 else [],
            "a spoken language, or work with people in several",
        ),
    }
    return {
        key: {"when": f"the posting asks for {when}", "latex": _section(title, said)}
        for key, (title, said, when) in found.items()
        if said
    }


def _items(profile: Entry, key: str) -> list[Entry]:
    return cast(list[Entry], profile.get(key) or [])


def _profile(profile: Entry) -> Entry:
    """Your profile as profile.yaml has it: what the AI reads, and apart from it, what only code sets on the
    page (latex, education, private)."""
    about = cast(Entry, profile.get("about") or {})
    schools = _newest(_items(profile, "education"))
    roles: list[Entry] = [
        {"id": e["id"], "title": _tex(e["title"]), "company": e.get("organization") or ""}
        | {"location": _tex(e.get("location")), "dates": _dates(e)}
        | _given(e, "kind", "points", "tools", "notes")
        for e in _newest(_items(profile, "experience"))
    ]
    roles += [
        {"id": e["id"], "title": _tex(e.get("role") or "Member"), "company": e["organization"]}
        | {"location": _tex(e.get("location")), "dates": _dates(e), "kind": "activity"}
        | _given(e, "points", "notes")
        for e in _newest(_items(profile, "activities"))
    ]
    projects = [
        {"id": e["id"], "name": e["name"]}
        | ({"dates": _dates(e)} if _dates(e) else {})
        | _given(e, "summary", "points", "tools", "notes")
        for e in _newest(_items(profile, "projects"))
    ]
    other: dict[str, list[str]] = {
        "publications": [str(e["title"]) for e in _items(profile, "publications")],
        "awards": [str(e["name"]) for e in _items(profile, "awards")],
        "certifications": [str(e["name"]) for e in _items(profile, "certifications")],
        "languages": [str(e["language"]) for e in _items(profile, "languages")],
        "interests": cast(list[str], profile.get("interests") or []),
    }
    contact = [about.get(k) for k in ("location", "email", "phone", "linkedin", "github", "website")]
    contact += cast(list[str], about.get("other_links") or [])
    contact += [_bare(str(x)) for x in contact[3:] if x]
    return (
        _given(about, "headline", "availability", "summary")
        | {"experiences": roles, "projects": projects}
        | {"skills": [{"name": s["name"], "skills": s["skills"]} for s in _items(profile, "skills")]}
        | {k: v for k, v in other.items() if v}
        | _given(profile, "more")
        | {
            "education": {"latex": " \\\\[4pt]\n".join(_school(e) for e in schools)},
            "private": {
                "contact": [str(x).strip() for x in contact if x and str(x).strip()],
                "education": [str(e["school"]) for e in schools]
                + [place for e in schools for place in _places(e.get("location"))],
            },
            "latex": {
                "documentclass": "\\documentclass{resume}",
                "geometry": f"{look.margins(look.DEFAULT)}\n\\usepackage{{look}}",
                "header": _header(about),
                "skills_table_open": "\\begin{tabular}{@{}l@{\\hspace{1em}}l@{}}",
            },
        }
    )


def _fit(profile: Entry) -> Entry:
    """How a page is filled: the newest role always on it, and more projects the fewer jobs there are."""
    name = str(cast(Entry, profile.get("about") or {}).get("name") or "")
    name = re.sub(r"[^A-Za-z0-9 ]", "", unicodedata.normalize("NFKD", name))
    jobs = len(_items(profile, "experience"))
    return {
        "file_name": "_".join([*(name.split() or ["Resume"]), "{company}"]),
        "max_roles": 4,
        "bullets": {"default": [1, 4]},
        "project_bullets": 3 if jobs < 3 else 2,
        "max_projects": max(1, 4 - jobs),
        "rhythm": [0.9, 1.4],
        "preamble": ["\\setrhythm{{rhythm}}"],
        "extras": _extras(profile),
        "short": True,
    }


def mark(profile: Entry, part: str) -> str:
    """The details a header ("about") or the schools ("education") print, as one short mark that changes when
    any of them does."""
    entries = [cast(Entry, profile["about"])] if part == "about" else _items(profile, part)
    printed = [[e.get(k) or "" for k in PRINTED[part]] for e in entries]
    return hashlib.sha256(json.dumps(printed, ensure_ascii=False).encode()).hexdigest()[:16]


def _in_order(roles: list[Entry], order: list[str]) -> list[Entry]:
    """The roles with those `order` names in its order, in the places they hold between them."""
    places = {role: i for i, role in enumerate(order)}
    known = iter(sorted((e for e in roles if e["id"] in places), key=lambda e: places[e["id"]]))
    return [next(known) if e["id"] in places else e for e in roles]


def _beside(entry: Entry, more: Entry) -> Entry:
    """An entry of Your profile's with what else is known of it, for as long as the entry doesn't say it: the
    old kit's list of work goes once there are points."""
    said = {k for k, v in entry.items() if v}
    if entry.get("points"):
        said |= {"work", "what", "numbers"}
    return entry | {k: v for k, v in more.items() if k not in said}


def _as_set(facts: Entry, profile: Entry, page: Entry) -> Entry:
    """The facts, with the page set as the person's own page.yaml says."""
    facts = cast(Entry, page.get("facts") or {}) | facts
    for key in ("experiences", "projects"):
        more = cast(dict[str, Entry], page.get(key) or {})
        facts[key] = [_beside(e, more.get(e["id"], {})) for e in cast(list[Entry], facts[key])]
    facts["experiences"] = _in_order(facts["experiences"], cast(list[str], page.get("order") or []))
    facts["latex"] = facts["latex"] | cast(Entry, page.get("latex") or {})
    header, school = (cast(Entry, page.get(k) or {}) for k in ("header", "education"))
    if header and header["of"] == mark(profile, "about"):
        facts["latex"] = facts["latex"] | {"header": header["latex"]}
    if school and school["of"] == mark(profile, "education"):
        facts["education"] = {"latex": school["latex"]}
    return facts


def kit_for(kit: dict[str, str]) -> dict[str, str]:
    """An account's whole kit: its own when it has its own facts, or the one its profile makes, with any other
    file of its own in place of the built-in one."""
    if "profile.json" not in kit:
        return kit
    profile = cast(Entry, json.loads(kit["profile.json"]))
    page = cast(Entry, yaml.safe_load(kit.get(PAGE, "")) or {})
    facts = _as_set(_profile(profile), profile, page)
    built = {
        "profile.yaml": yaml.safe_dump(facts, sort_keys=False, allow_unicode=True, width=110),
        "PIPELINE.md": "",
        "fit.yaml": yaml.safe_dump(_fit(profile), sort_keys=False, allow_unicode=True, width=110),
        "look.sty": look.sty(look.DEFAULT),
        "resume.cls": (FILES / "resume.cls").read_text(encoding="utf-8"),
        "verify_resume.py": (FILES / "verify_resume.py").read_text(encoding="utf-8"),
    }
    if cast(Entry, page.get("latex") or {}).get("geometry"):
        del built["look.sty"]  # Their own margins replace the look's, so nothing on the page reads it.
    return built | {k: v for k, v in kit.items() if k not in ("profile.json", PAGE, BEFORE)}
