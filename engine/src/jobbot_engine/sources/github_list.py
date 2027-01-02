"""The GitHub internship lists, read as a source of postings.

Most internships are posted on boards jobbot doesn't read itself: Oracle, iCIMS, SmartRecruiters, a company's
own site. The SimplifyJobs and vanshb03 lists track those by hand, across every site, usually within hours, so
every row on them is a posting. coawp.com's list does the same for Canada (its data is CC BY 4.0, credited
where the app shows the source). A row that isn't in its list's shape is left out, and said. Where the same
job is on a board jobbot reads itself, the row carries the native posting's id as its alias, and the native
copy, which has the full description, wins.
"""

from __future__ import annotations

import json
import logging
import re
from collections import Counter
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlparse

from jobbot_engine.model import Listing, SourceKind
from jobbot_engine.schema import is_uri
from jobbot_engine.sources.base import Detail, Json, answer_list, from_listing, items, obj, text, timestamp
from jobbot_engine.sources.detect import native_id
from jobbot_engine.sources.http import Http, SourceError

log = logging.getLogger(__name__)

LISTS = {
    "simplify": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/"
    ".github/scripts/listings.json",
    "vansh": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/.github/scripts/listings.json",
    "coawp": "https://raw.githubusercontent.com/coawp-com/Canadian-Tech-Internships-2027/main/listings.json",
}


@dataclass(frozen=True)
class _Names:
    """What a list calls the parts of a row that lists name differently."""

    company: str = "company_name"
    url: str = "url"
    posted: str = "date_posted"


_NAMES = {"coawp": _Names(company="company", url="apply_url", posted="posted")}
# A list named by its repository, owner/repo, is read from the same place in it as the two above.
_BY_REPOSITORY = "https://raw.githubusercontent.com/{}/dev/.github/scripts/listings.json"
# Hosts of the short links a list gives in place of a job's own link (every vansh row's). Where one leads is
# asked once (Http.location), so the row is known for the job it is: on its board, and on the other lists.
SHORT_LINK_HOSTS = frozenset({"go.vansh.nyc"})

# The Simplify list was 12.7 MB on 2026-10-03, 37 MB once read, and grows through the season. A board's 10 MB
# cap would refuse it, so a list may be up to 40 MB. The lists are read after the boards, not alongside them.
LIST_CAP = 40 * 1024 * 1024

# What the lists record about sponsorship, and which of those rule a seat out. Only these reach the
# description, so that "Offers Sponsorship" is never read by a rule as a mention of sponsorship.
BLOCKS = {"Does Not Offer Sponsorship", "U.S. Citizenship is Required"}


def list_url(org: str) -> str:
    if org in LISTS:
        return LISTS[org]
    if re.fullmatch(r"[\w.-]+/[\w.-]+", org):
        return _BY_REPOSITORY.format(org)
    raise SourceError(f"There's no GitHub list called {org}")


def is_short(url: str) -> bool:
    return urlparse(url).netloc.lower() in SHORT_LINK_HOSTS


def twin_key(company: str, title: str) -> str:
    """What a list row and a native posting share when they're the same job: company and title, letters only.

    The last resort when a row names no posting and its link doesn't match one (link_key).
    """

    def key(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", value.lower())

    return f"{key(company)}|{key(title)}"


def link_key(url: str) -> str | None:
    """What a list row's link and a native posting's link share when they're the same job, or None.

    The same job's link differs between a list and the board in ways that don't change the job: tracking
    parameters, letter case, a trailing slash, and on Workday the site name, a language part and a suffix on
    the requisition number (`/private/job/.../Mobile-Engineer_R-110306` is `/search/job/..._R-110306-1`).
    So a Workday link is known by its company and requisition number; any other by the rest of its address.
    A link to the job's form is the job's own on Ashby (`<posting>/application`) and Lever
    (`<posting>/apply`), and a page shown inside another (`embed=true`, `in_iframe=1`) is the same page.
    Where the board gives a job a number or id of its own, the job is known by that wherever it's shown
    (_numbered, _icims_job, _careers_site_job): lists and boards link the same job at different addresses.
    """
    parsed = urlparse((url or "").strip())
    host = parsed.netloc.lower().removeprefix("www.")
    if not host:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) > 2 and parts[-1].lower() == _FORM.get(host):
        parts = parts[:-1]
    if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")):
        if host.endswith(".myworkdaysite.com"):
            tenant = parts[1].lower() if len(parts) > 1 and parts[0] == "recruiting" else None
        else:
            tenant = host.split(".")[0]
        if len(parts) > 1 and parts[-1].lower() == "apply":
            parts = parts[:-1]
        # A bare wd5.myworkdayjobs.com link doesn't say whose job it is.
        if not tenant or re.fullmatch(r"wd\d+", tenant) or "job" not in parts or "_" not in parts[-1]:
            return None
        # A repost adds "-1" to a long number: R-110306-1 is R-110306, but JR-2026-07 isn't JR-2026-08.
        requisition = re.sub(r"(?<=\d{5})-\d{1,2}$", "", parts[-1].rsplit("_", 1)[1].lower())
        return f"workday|{tenant}|{requisition}"
    query = parse_qsl(parsed.query)
    known = (
        _numbered(host, parts, {k.lower(): v for k, v in query})
        or _icims_job(host, parts, query)
        or _careers_site_job(host, parts)
    )
    if known is not None:
        return known
    kept = sorted(
        (k, v) for k, v in query if not k.lower().startswith("utm_") and k.lower() not in _NOT_THE_JOB
    )
    return f"{host}/{'/'.join(parts).lower()}?{urlencode(kept)}"


def _numbered(host: str, parts: list[str], query: dict[str, str]) -> str | None:
    """A job by the number or id its board gives it, which no other company's job there has. A Greenhouse job
    is on two Greenhouse addresses, in a form (`embed/job_app?token=`) and on the company's own page
    (`?gh_jid=`), and an Ashby job on each of the company's Ashby boards and on its own page
    (`?ashby_jid=`)."""

    def after(name: str) -> str:
        return parts[parts.index(name) + 1] if name in parts[:-1] else ""

    number = query.get("gh_jid", "")
    if host.endswith("greenhouse.io"):
        number = after("jobs") or query.get("token", "") or number
    if re.fullmatch(r"\d{6,}", number):
        return f"greenhouse|{number}"
    ashby = parts[1] if host == "jobs.ashbyhq.com" and len(parts) > 1 else query.get("ashby_jid", "")
    if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", ashby.lower()):
        return f"ashby|{ashby.lower()}"
    # Google's own link ends the number with the title, and carries the search it was found by.
    if host in ("google.com", "careers.google.com"):
        found = re.match(r"\d{10,}(?=-|$)", after("results"))
        return f"google|{found[0]}" if found else None
    # Jobvite's and JazzHR's ids tell capitals from small letters.
    if host == "jobs.jobvite.com" and after("job"):
        return f"jobvite|{after('job')}"
    if host == "apply.workable.com" and after("j"):
        return f"workable|{after('j').lower()}"
    if host.endswith(".applytojob.com") and re.fullmatch(r"[A-Za-z0-9]{10}", after("apply")):
        return f"jazzhr|{after('apply')}"
    return None


def _careers_site_job(host: str, parts: list[str]) -> str | None:
    """A job on a company's careers site that shows its Workday jobs, by company and requisition number:
    `careers.acme.com/us/en/job/JR10105/...` is `acme.wd5.myworkdayjobs.com/.../..._JR10105`. None where the
    address names no company (`careers.acme.com.au`)."""
    labels = host.split(".")
    if len(parts) < 4 or parts[2] != "job" or len(parts[1]) != 2 or len(labels) < 2:
        return None
    company, requisition = labels[-2], parts[3].lower()
    if len(company) < 3 or company in {"com", "net", "org"}:
        return None
    return f"workday|{company}|{requisition}" if re.fullmatch(r"[a-z]{0,4}-?\d{5,}", requisition) else None


# Words an iCIMS address ends with that name no company, long enough to be taken for one.
_NO_COMPANY = frozenset({
    "america", "americas", "apply", "associate", "associates", "campus", "canada", "career", "careers",
    "college", "corporate", "early", "earlycareers", "earlytalent", "emea", "employee", "employees",
    "experienced", "external", "europe", "general", "global", "graduate", "graduates", "group", "hourly",
    "india", "intern", "internal", "international", "interns", "internship", "internships", "north",
    "northamerica", "professional", "professionals", "recruiting", "retail", "salaried", "search", "staff",
    "stores", "student", "students", "talent", "united", "university", "usajobs",
})  # fmt: skip


def _icims_job(host: str, parts: list[str], query: list[tuple[str, str]]) -> str | None:
    """An iCIMS job, by its company and number: `us-corp-acme.icims.com/jobs/75798/job` is the job at
    `careers.acme.com/jobs/75798?icims=1` and `acme.jibeapply.com/jobs/75798?icims=1`. Job numbers are each
    company's own, so where the word is too short or common to name one (`careers-us`, `acme-careers`), the
    job is known by its whole host. None for any other link."""
    if len(parts) < 2 or parts[0] != "jobs" or not parts[1].isdigit():
        return None
    labels = host.split(".")
    if host.endswith(".icims.com"):
        company = labels[0].rsplit("-", 1)[-1]
    elif host.endswith(".jibeapply.com"):
        company = labels[0]
    elif ("icims", "1") in query and len(labels) >= 2:
        company = labels[-2]
    else:
        return None
    named = len(company) >= 5 and company not in _NO_COMPANY
    return f"icims|{company if named else host}|{parts[1]}"


# The last part of a link to a job's form, by the boards that keep it at `<posting>/<form>`.
_FORM = {"jobs.ashbyhq.com": "application", "jobs.lever.co": "apply"}
# What a link says besides the job: that the page is shown inside another, in which language or on which
# device, and who sent the reader.
_NOT_THE_JOB = frozenset({"embed", "in_iframe", "ats", "gh_src", "lang", "mobile", "needsredirect"})
# The keys link_key makes of a job's own number or id, which always name one job.
_ONE_JOB = ("workday|", "greenhouse|", "ashby|", "google|", "jobvite|", "workable|", "jazzhr|", "icims|")


def job_link(url: str) -> str | None:
    """A link's link_key, if the link names one job: its path or query carries a job's number (3 digits or
    more, and not a year) or id (8 letters and digits or more, as in a UUID). A careers page many jobs share
    names none, even with a year in it (`/students/2027-internships`) or a digit in its host."""
    key = link_key(url)
    if key is None:
        return None
    if key.startswith(_ONE_JOB):
        return key
    parsed = urlparse(url.strip())
    words = re.split(
        r"[^a-z0-9]+", f"{parsed.path} {' '.join(v for _, v in parse_qsl(parsed.query))}".lower()
    )
    return key if any(_names_a_job(word) for word in words) else None


def own_number(link: str) -> tuple[str, str] | None:
    """The kind of board and the number or id it gives the job, for a job_link made of one; None for one made
    of the page's address."""
    return (link.split("|", 1)[0], link.rsplit("|", 1)[1]) if link.startswith(_ONE_JOB) else None


def job_numbers(link: str) -> tuple[str, frozenset[str]]:
    """Where a job_link's numbers and ids are from, the kind of board or the site, and what they are."""
    own = own_number(link)
    if own is not None:
        return own[0], frozenset({own[1]})
    site, _, rest = link.partition("/")
    return site, frozenset(word for word in re.split(r"[^a-z0-9]+", rest.lower()) if _names_a_job(word))


def _names_a_job(word: str) -> bool:
    if word.isdigit():
        return len(word) >= 3 and not re.fullmatch(r"(19|20)\d\d", word)
    return len(word) >= 8 and any(c.isdigit() for c in word) and re.fullmatch(r"[0-9a-f]+", word) is not None


class GithubList:
    kind: SourceKind = "github_list"

    def openings(self, org: str, company: str, http: Http) -> list[Listing]:
        what = f"the {company} list"
        names = _NAMES.get(org, _Names())
        found: list[Listing] = []
        urls: set[str] = set()
        ids: set[str] = set()
        wrong: Counter[str] = Counter()
        rows = http.get_json(list_url(org), what=what, cap=LIST_CAP)
        answer_list(rows, what)
        for row in map(obj, items(rows)):
            # No category is left out here: the person's kinds and role words decide, and name their rule.
            if row.get("active") is False or row.get("is_visible") is False:
                continue
            url = text(row.get(names.url))
            if (why := _wrong(row, names, url)) is not None:
                wrong[why] += 1
            elif url not in urls:
                urls.add(url)
                listing = _listing(org, url, row, names)
                if listing.external_id in ids:  # one posting, which each would write over on every read
                    wrong["with another row's id"] += 1
                    continue
                ids.add(listing.external_id)
                found.append(listing)
        for why, n in wrong.items():
            log.warning("%s: left out %d %s %s", what, n, "row" if n == 1 else "rows", why)
        if wrong and not found:  # taken for an empty list, it would close every job it had
            raise SourceError(f"{what} answered in a shape it doesn't usually have")
        return found

    def detail(self, listing: Listing, http: Http) -> Detail:
        return from_listing(listing)


def _wrong(row: Json, names: _Names, url: str) -> str | None:
    """Why a row can't be read as a job, said after "left out 2 rows", or None when it can."""
    if not row:
        return "in a shape a job's record doesn't have"
    if not url.lower().startswith(("http://", "https://")) or not is_uri(url):
        return "with no web address to apply at"
    if not text(row.get(names.company)) or not text(row.get("title")):
        return "with no company or title"
    try:
        json.dumps(row, ensure_ascii=False).encode()
    except UnicodeEncodeError:  # half of a character's pair, which JSON allows and no database takes
        return "with letters that can't be saved"
    return None


def _listing(org: str, url: str, row: Json, names: _Names) -> Listing:
    sponsorship = text(row.get("sponsorship"))
    return Listing(
        source_id=f"github_list:{org}",
        kind="github_list",
        org=org,
        external_id=" ".join(text(row.get("id")).split()) or url,
        company=text(row.get(names.company)),
        title=text(row.get("title")),
        location="; ".join(text(place) for place in items(row.get("locations"))),
        url=url,
        posted_at=timestamp(row.get(names.posted)),
        # The list says which terms a row is for; the title often doesn't.
        terms=tuple(text(term) for term in items(row.get("terms")) if text(term)),
        description=f"Sponsorship: {sponsorship}" if sponsorship in BLOCKS else "",
        alias=native_id(url),
        degrees=tuple(sorted({text(d) for d in items(row.get("degrees")) if text(d)})),
    )
