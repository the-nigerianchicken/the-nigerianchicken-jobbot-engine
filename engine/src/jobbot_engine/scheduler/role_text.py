"""The part of a posting's description about the role, for Best match.

Many descriptions open with the company ("About us", "Who we are") and close with benefits and the law. Best
match reads the role's own sections: from the first heading about the role or the person it wants, leaving out
sections about the company, pay, benefits and the law. A description with no such heading loses an opening
paragraph about the company and closing ones about benefits or the law. On his 49 applied jobs this, with
Qwen3's vectors, put them in the top 1.4% of a day's New instead of 3.3% (2026-12-14).
"""

from __future__ import annotations

import re

_ROLE = re.compile(
    r"\b(respons|what you.?ll|what you will|you will|the role|your role|"
    r"about the (role|job|position|opportunity)|role (summary|overview|description)|"
    r"job (summary|description|details|overview)|position (summary|overview)|"
    r"duties|day.to.day|in this role|the opportunity|what we.?re looking|who you are|about you|you have|"
    r"you bring|requirement|qualification|skills|experience|must.have|nice.to.have|preferred|basic|minimum|"
    r"what you need|ideal candidate|summary|overview|key|impact|tasks)",
    re.I,
)
_ABOUT_ROLE = re.compile(r"\babout (the )?(role|job|position|opportunity|you|this)\b", re.I)
_ELSE = re.compile(
    r"\b(about\b|who we are|our (company|story|mission|values|culture)|why (join|work)|life at|benefit|"
    r"perks|what we offer|we offer|compensation|salary|pay (range|transparency)|"
    r"equal (employment|opportunity)|eeo\b|"
    r"accommodat|privacy|diversity|inclusion|disclaimer|our commitment|how to apply|application process|"
    r"recruit|e-?verify|fraud)",
    re.I,
)
# What closes a description without role headings: _ELSE, less a bare "about", which role paragraphs use.
_CLOSING = re.compile(_ELSE.pattern.replace(r"about\b|", r"about (us|the company)\b|"), re.I)
_BULLET = re.compile(r"^\s*([-•·–▪◦●]|\*(?!\*)|\d+[.)]\s)")
_COMPANY_OPENING = re.compile(
    r"\b(we are|we're|our mission|founded|headquartered|our (team|company|customers)|join us|at \w+,|"
    r"is a (leading|global))",
    re.I,
)
_FOR_THE_PERSON = re.compile(r"\byou\b|this role|intern", re.I)
SHORTEST = 200


def _is_else(heading: str) -> bool:
    return bool(_ELSE.search(heading)) and not _ABOUT_ROLE.search(heading)


def _heading(line: str) -> str | None:
    """The line as a heading, if it looks like one: not a bullet, short, and ending in a colon or without a
    full stop."""
    if _BULLET.match(line):
        return None
    text = line.strip().strip("*#: ").strip()
    if not text or len(text) > 70:
        return None
    if line.strip().endswith(":") or (len(text.split()) <= 7 and not text.endswith(".")):
        return text
    return None


def role_text(description: str) -> str:
    """The description's sections about the role, or, without role headings, the description less an opening
    about the company and closing paragraphs about benefits or the law."""
    if not description.strip():
        return ""
    sections: list[tuple[str, list[str]]] = [("", [])]
    for line in description.splitlines():
        heading = _heading(line)
        if heading is None:
            sections[-1][1].append(line)
        else:
            sections.append((heading, []))
    first = next(
        (
            n
            for n, (heading, _) in enumerate(sections)
            if heading and _ROLE.search(heading) and not _is_else(heading)
        ),
        None,
    )
    if first is not None:
        kept = "\n".join(
            (f"{heading}:\n" if heading else "") + "\n".join(body)
            for heading, body in sections[first:]
            if not (heading and _is_else(heading))
        ).strip()
        if len(kept) > SHORTEST:
            return kept
    paragraphs = [p for p in re.split(r"\n\s*\n", description) if p.strip()]
    while (
        len(paragraphs) > 1
        and _COMPANY_OPENING.search(paragraphs[0])
        and not _FOR_THE_PERSON.search(paragraphs[0])
    ):
        paragraphs = paragraphs[1:]
    while (
        len(paragraphs) > 1
        and _CLOSING.search(paragraphs[-1][:200])
        and not _FOR_THE_PERSON.search(paragraphs[-1])
    ):
        paragraphs = paragraphs[:-1]
    return "\n\n".join(paragraphs).strip()
