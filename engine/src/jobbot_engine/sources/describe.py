"""A posting's description, read from the page its link leads to.

The GitHub lists carry no descriptions, and neither do Job Bank's feed, LinkedIn's search, Microsoft's or
Shopify's (PAGE_KINDS), so a rule about what a posting says can't judge them, and he can't read them in the
app. Most job pages carry the posting as JSON-LD, which is read first; Fitzii, amazon.jobs, TikTok, ByteDance,
SuccessFactors career sites, Job Bank, Greenhouse's embedded pages, Rippling, Apple, UltiPro, Shopify,
Paylocity, Jobvite, Comeet, Dayforce, JazzHR, Yello, Avature, Breezy, Taleo, governmentjobs.com, Google and
Goldman Sachs write it in the page's own boxes or data instead. The job sites whose pages are built in
the browser, or whose list links lead to a page without it (Greenhouse, SmartRecruiters, Oracle, Workable,
Lever's apply page, a company's own page holding a Greenhouse job), are asked through their own APIs, and
Workday, LinkedIn, Microsoft, Tesla, Dover, BambooHR, ADP and IBM only through theirs: Workday's page is
built in the browser and sits behind the same bot check as its record, so asking both doubled the chance of
meeting it.
LinkedIn doesn't welcome automated reading, so its pages are asked one at a time, LINKEDIN_GAP apart.
A short link (go.vansh.nyc) is followed to the page it stands for, and the site is known from there.
A LinkedIn or Job Bank description that links to a company board jobbot reads (GROWN_KINDS) names it, so the
shared catalogue of boards grows by the boards employers send people to.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, cast
from urllib.parse import parse_qs, quote, unquote, urlparse, urlunparse

from jobbot_engine import places
from jobbot_engine.model import SourceKind
from jobbot_engine.sources.detect import from_url
from jobbot_engine.sources.html import strip
from jobbot_engine.sources.http import Http, NotThere, Refused, SourceError, TurnedAway, Waits
from jobbot_engine.sources.ibm import job_text

log = logging.getLogger(__name__)

# A JSON-LD description shorter than this is a teaser, and a job site's API, if there's one, has the posting.
FULL = 300
# Pages read at once: enough to describe a run's new postings in seconds, few enough to be polite.
WORKERS = 8
MOST = 20000  # the contract's longest description
LD_JSON = re.compile(r"<script[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)
_FITZII_BOX = re.compile(r"<div id=[\"']description[\"'][^>]*>", re.I)
_FITZII_LABEL = re.compile(r"<span class=[\"']posting-attribute[\"']>.*?</span>", re.S | re.I)
# amazon.jobs: each part of the posting is a section that opens with its heading.
_AMAZON_SECTION = re.compile(r"<div class=[\"']section[\"']>(?=\s*<h2)", re.I)
# TikTok and ByteDance: a short heading paragraph, then the part's text, its line breaks kept.
_HEADED = re.compile(
    r"<p\b[^>]*>([^<]{1,60})</p>\s*<p class=[\"'][^\"']*\bwhitespace-pre-line\b[^\"']*[\"']>(.*?)</p>",
    re.S | re.I,
)
# TikTok since late 2026: each part's heading with an id, then its text. The bold one only heads the pay.
_TIKTOK_PART = re.compile(
    r"<h4\b[^>]*\brich-text-heading\b[^>]*>([^<]{1,60})</h4>\s*"
    r"<p\b(?![^>]*font-weight:bold)[^>]*white-space:pre-line[^>]*>(.*?)</p>",
    re.S | re.I,
)
# A SuccessFactors career site, on whatever domain the company gives it.
_SUCCESSFACTORS_BOX = re.compile(r"<span\b[^>]*\bclass=[\"']jobdescription[\"'][^>]*>", re.I)
# Its newer pages: boxes marked as the description, or one labelled so among those for the title and place.
_SUCCESSFACTORS_PARTS = re.compile(r"<span\b[^>]*\bitemprop=[\"']description[\"'][^>]*>", re.I)
_SUCCESSFACTORS_LABELLED = re.compile(
    r"<span class=[\"']joblayouttoken-label[\"'][^>]*>([^<]*)</span>\s*<span\b[^>]*>", re.I
)
_AVATURE_LABELLED = re.compile(
    r"<div class=[\"']article__content__view__field__label[\"']>([^<]*)</div>\s*"
    r"<div class=[\"']article__content__view__field__value[\"']>",
    re.I,
)
# Siemens labels nothing: its facts are a few words each, and the posting's parts are the long boxes.
_AVATURE_VALUE = re.compile(r"<div class=[\"']article__content__view__field__value[\"']>", re.I)
_A_FACT = 200  # characters: a box shorter than this is a fact about the job, not a part of its posting
# The labels, of all those a page gives a posting's parts, that open its description.
_DESCRIBES = re.compile(r"descri|qualif|requirement|responsib", re.I)
_JAZZHR_BOX = re.compile(r"<div\b[^>]*\bid=[\"']job-description[\"'][^>]*>", re.I)
_YELLO_BOX = re.compile(r"<section\b[^>]*\bclass=[\"']job-details__description\b[^\"']*[\"'][^>]*>", re.I)
# Comeet's page builds itself from this.
_COMEET_DATA = re.compile(r"\bPOSITION_DATA\s*=\s*(?=\{)")
# Job Bank keeps the whole posting, as plain text, in a hidden span; the page shows only parts of it.
_JOBBANK_BOX = re.compile(r"<span\b[^>]*\bproperty=[\"']description[\"'][^>]*>(.*?)</span>", re.S | re.I)
# Greenhouse's newer pages, its embedded ones among them: the description box, before the form.
_GREENHOUSE_BOX = re.compile(r"<div\b[^>]*\bclass=[\"']job__description\b[^\"']*[\"'][^>]*>", re.I)
# A Next.js page's own data, which Rippling's job pages are built from.
_NEXT_DATA = re.compile(r"<script\b[^>]*\bid=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>", re.S | re.I)
# Apple's job page builds itself from this, a JSON string inside the page's script.
_APPLE_DATA = re.compile(r'__staticRouterHydrationData\s*=\s*JSON\.parse\(("(?:[^"\\]|\\.)*")\)', re.S)
# LinkedIn's public job page, the one its job search shows: the description is its "show more" box.
_LINKEDIN_BOX = re.compile(r"<div\b[^>]*\bclass=[\"']show-more-less-html__markup\b[^\"']*[\"'][^>]*>", re.I)
_LINKEDIN_JOB = re.compile(r"/jobs/view/(?:[^/?#]*-)?(\d{6,})")
# UltiPro's job page builds itself from the posting it hands this script call.
_ULTIPRO_DATA = re.compile(r"CandidateOpportunityDetail\(")
_SHOPIFY_BOX = re.compile(r"<div\b[^>]*\bitemprop=[\"']description[\"'][^>]*>", re.I)
# Paylocity's pages without JSON-LD: the boxes after the "Description" and "Requirements" headings, the second
# being where a page says it won't sponsor a visa. Its salary and benefits boxes are left out.
_PAYLOCITY_PART = re.compile(
    r"<div class=[\"']job-listing-header[\"']>\s*(Description|Requirements)\s*</div>\s*<div\b[^>]*>", re.I
)
_BREEZY_BOX = re.compile(r"<div\b[^>]*\bid=[\"']description[\"'][^>]*>", re.I)
_GOVERNMENTJOBS_BOX = re.compile(r"<div\b[^>]*\bid=[\"']details-info[\"'][^>]*>", re.I)
# Google's job page: each part under a heading of its own, the only ones on the page without a class.
_GOOGLE_PART = re.compile(r"<h3>([^<]{1,60})</h3>(.*?)(?=<h3\b|</div>)", re.S | re.I)
# Taleo's page fills itself from this list of strings; those of the posting's parts are HTML, URL-encoded
# behind a mark, and most are there twice.
_TALEO_DATA = re.compile(
    r"api\.fillList\('requisitionDescriptionInterface', 'descRequisition', \[(.*?)\]\);", re.S
)
_TALEO_PART = re.compile(r"'!\*!((?:[^'\\]|\\.)*)'", re.S)
_JOBVITE_BOX = re.compile(r"<div\b[^>]*\bclass=[\"']jv-job-detail-description\b[^\"']*[\"'][^>]*>", re.I)
# The job sites that write the description into one box of their page, and where that box opens.
_BOXES = {
    "shopify.com": _SHOPIFY_BOX,
    "jobs.jobvite.com": _JOBVITE_BOX,
    "governmentjobs.com": _GOVERNMENTJOBS_BOX,
}
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"

# The kinds of source whose listings come without a description, so each posting's page is read for one, as
# soon as it's found and later for the ones stored before (scheduler/read.py and run.py).
PAGE_KINDS: frozenset[SourceKind] = frozenset({"github_list", "jobbank", "linkedin", "microsoft", "shopify"})
# How long a posting waits to be asked for again, after each time its page failed or said nothing: a site can
# be down for days (iCIMS, 2026-12-30) or show a notice in the posting's place. After the last it's left
# without a description.
PAGE_WAITS = (
    timedelta(hours=1),
    timedelta(hours=6),
    timedelta(days=1),
    timedelta(days=2),
    timedelta(days=4),
    timedelta(days=7),
)
# Seconds between two LinkedIn pages: its own search asks one every 6 (sources/linkedin.py).
LINKEDIN_GAP = 3.0
# The boards a description's links add to the catalogue: the ones a person's picks can come from.
GROWN_KINDS: frozenset[SourceKind] = frozenset({"greenhouse", "lever", "ashby", "workday"})
_LINK = re.compile(r"""https?://[^\s"'<>)\\]+""")

Ask = Callable[[Http], str]


@dataclass(frozen=True)
class Page:
    """What a list posting's page says: its description, and the one country the job's own site puts it in
    when that site says it's at one place only (Workday). None when the site doesn't say, says more places,
    or wasn't asked."""

    text: str
    country: str | None = None
    # The company boards a LinkedIn or Job Bank description links to, as (kind, org): GROWN_KINDS only.
    boards: tuple[tuple[SourceKind, str], ...] = ()
    # The page is gone or refuses jobbot.
    final: bool = False

    @property
    def empty(self) -> bool:
        """Whether it said nothing, but may later: a notice in the posting's place, or a site jobbot can't
        read yet."""
        return not self.text and not self.final and self.country is None


Read = Page | SourceError | None  # what describe_all says of each link


def describe(http: Http, url: str) -> str:
    """The description as readable text, or "" when nothing jobbot can read has one.

    The page itself not answering raises its SourceError, so the caller can say why, and an ask that waits
    (the run's time, a resting host) raises too. A job site's API failing otherwise leaves what the page had.
    """
    return read_page(http, url).text


def read_page(http: Http, url: str, country: bool = False) -> Page:
    """The description, and with `country` the one country the job's own site puts it in. Only a Workday
    job's record says that, and the record holds the description too, so it's asked once for both. A record
    that isn't found, refuses jobbot or isn't the shape expected leaves the page to be read."""
    url = _posting_page(url)
    api = workday_api(url)
    try:
        info = _workday_record(http, api) if api is not None else None
    except (NotThere, Refused, ValueError):  # not at the address jobbot made, or misread: try the page
        info = None
    if info is not None:
        return Page(_joined(info.get("jobDescription")), _sole_country(info) if country else None)
    job = _LINKEDIN_JOB.search(urlparse(url).path) if _is_linkedin(url) else None
    if job is not None:
        number = job[1]
        guest = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{number}"
        _, page = http.get_page(guest, what=f"LinkedIn job {number}")
        box = _LINKEDIN_BOX.search(page)
        inside = _inside(page, box.end(), "div") if box else ""
        return Page(_box_text(inside), boards=boards_in(inside))
    direct = _direct(url)
    if direct is not None:
        return Page(direct(http))
    greenhouse = _greenhouse_job(url)
    try:
        final, page = http.get_page(url)
    except Refused:  # a company's page refusing jobbot (Epic's 403) may hold a job Greenhouse has
        if greenhouse is None:
            raise
        return Page(greenhouse(http))
    found = from_page(page) or _from_box(final, page)
    if urlparse(final).netloc.lower().removeprefix("www.") == "jobbank.gc.ca":
        box = _JOBBANK_BOX.search(page)
        return Page(found, boards=boards_in(box[1]) if box else ())
    if len(found) >= FULL:
        return Page(found)
    # Asked by the link too: Oracle moves some to the company's own address, which names no job site.
    ask = _api(final) or _api(url) or _greenhouse_job(final) or greenhouse
    if ask is None:
        return Page(found)
    try:
        return Page(ask(http) or found)
    except Waits:
        raise
    except (SourceError, LookupError, TypeError, AttributeError):  # gone, or not the shape expected
        return Page(found)


def _posting_page(url: str) -> str:
    """The posting's page behind a link to its form (Breezy's), which doesn't have the description."""
    parsed = urlparse(url)
    if not parsed.netloc.lower().endswith(".breezy.hr"):
        return url
    return urlunparse(parsed._replace(path=re.sub(r"/apply/?$", "", parsed.path)))


def _workday_record(http: Http, api: str) -> dict[str, Any] | None:
    """A Workday job's record (sources/workday.py), or None when it isn't the shape expected."""
    info = http.get_json(api, what="the Workday job's record")
    found = cast(dict[str, Any], info).get("jobPostingInfo") if isinstance(info, dict) else None
    return cast(dict[str, Any], found) if isinstance(found, dict) else None


def _sole_country(info: dict[str, Any]) -> str | None:
    """The country a Workday job's record puts it in, when it names no other place; None for a record that
    names more places or a country jobbot doesn't know.

    The record's place names themselves aren't taken: they're often Workday's own codes and addresses
    ("CA-AB-Calgary", "Customer Support Center"), read worse than the list's.
    """
    if info.get("additionalLocations"):
        return None
    country = cast(dict[str, Any], info.get("country") or {})
    return places.home_country(str(country.get("descriptor") or ""))


def _greenhouse_job(url: str) -> Ask | None:
    """A company's own job page that holds a Greenhouse job (?gh_jid=), asked through Greenhouse's page for
    that job: it redirects to one that names the company's board, whose box or API has the posting. None for
    any other page."""
    if urlparse(url).netloc.lower().endswith("greenhouse.io"):
        return None
    job = parse_qs(urlparse(url).query).get("gh_jid", [""])[0]
    if not job.isdigit():
        return None

    def greenhouse(http: Http) -> str:
        final, page = http.get_page(
            f"https://boards.greenhouse.io/embed/job_app?token={job}", what=f"Greenhouse job {job}"
        )
        found = from_page(page) or _from_box(final, page)
        board = parse_qs(urlparse(final).query).get("for", [""])[0]
        if len(found) >= FULL or not board:
            return found
        api = f"https://boards-api.greenhouse.io/v1/boards/{quote(board)}/jobs/{job}"
        return _joined(http.get_json(api, what=f"Greenhouse posting {job}")["content"]) or found

    return greenhouse


def workday_api(url: str) -> str | None:
    """A Workday job link's record in Workday's API (sources/workday.py), or None for any other link."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]
    if "job" not in parts:
        return None
    at = parts.index("job")
    # The language a link may start with (en-US) isn't part of the board's address.
    before = [part for part in parts[:at] if not re.fullmatch(r"[a-z]{2}-[a-z]{2}", part, re.I)]
    if host.endswith(".myworkdayjobs.com"):
        tenant, sites = host.split(".")[0], before
    elif host.endswith(".myworkdaysite.com") and len(before) == 3 and before[0] == "recruiting":
        tenant, sites = before[1], before[2:]
    else:
        return None
    if len(sites) != 1 or at + 1 >= len(parts):
        return None
    job = "/".join(parts[at + 1 :])
    return f"https://{host}/wday/cxs/{tenant.replace('-', '_')}/{sites[0]}/job/{job}"


def describe_all(
    http: Http, urls: Sequence[str], stop_by: float | None, listed: Sequence[str] = ()
) -> list[Read]:
    """Each link's description, 8 read at once, until time.monotonic() `stop_by`. One link failing never
    stops the others. `listed` is the place the list gives each link: where it names a country alone, the
    country the job's own site gives is read too (read_page).

    A Page is what was read: its text "" when the page is gone or refuses jobbot, which is final, or has
    nothing it can read. A SourceError is a page that was asked and failed in a way that passes (down, too
    slow). That and a page with nothing are tried again later, spread out by PAGE_WAITS. None is a page not
    asked in time, or one whose host turned the run away (a bot check, too many requests): that's the host's
    doing, not the page's, so it waits for a later run without counting as a try.
    """
    asks = [places.names_a_country(place) for place in listed] or [False] * len(urls)

    def one(url: str, ask: bool) -> Read:
        if stop_by is not None and time.monotonic() >= stop_by:
            return None
        try:
            return read_page(http, url, ask)
        except (Waits, TurnedAway):  # not asked, or turned away: asked again later
            return None
        except (NotThere, Refused) as error:
            log.info("no description at %s: %s", url, error)
            return Page("", final=True)
        except SourceError as error:
            return error
        except Exception:  # a page jobbot misread: nothing it can read, for now
            log.exception("couldn't read the description at %s", url)
            return Page("")

    def lightly(items: list[tuple[int, str, bool]]) -> None:
        """LinkedIn's pages, one at a time and LINKEDIN_GAP apart, in a worker of their own; each read is
        kept as it comes, so the time running out keeps the ones already read."""
        for done, (at, url, ask) in enumerate(items):
            if done:
                _pause(LINKEDIN_GAP)
            if stop_by is not None and time.monotonic() >= stop_by:
                return
            lane_reads[at] = one(url, ask)

    if not urls:
        return []
    pairs = list(zip(urls, asks, strict=True))
    slow = [(at, url, ask) for at, (url, ask) in enumerate(pairs) if _is_linkedin(url)]
    lane_reads: dict[int, Read] = {}
    # Not a with block: its end waits for every page, and a page still answering at `stop_by` is left to
    # finish on its own while the run goes on.
    pool = ThreadPoolExecutor(max_workers=min(WORKERS, len(urls)) + (1 if slow else 0))
    futures = {at: pool.submit(one, url, ask) for at, (url, ask) in enumerate(pairs) if not _is_linkedin(url)}
    lane = pool.submit(lightly, slow) if slow else None
    waiting: list[Future[Any]] = [*futures.values(), *([lane] if lane is not None else [])]
    wait(waiting, timeout=None if stop_by is None else max(0.0, stop_by - time.monotonic()))
    pool.shutdown(wait=False, cancel_futures=True)
    reads: list[Read] = [None] * len(urls)
    for at, future in futures.items():
        reads[at] = future.result() if future.done() and not future.cancelled() else None
    for at, read in dict(lane_reads).items():
        reads[at] = read
    return reads


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _is_linkedin(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def with_page(listed: str, text: str) -> str:
    """The description the list gave (a sponsorship line, or nothing) and then the page's, cut to fit. One
    that already holds the page's text, read before, has it replaced by the page as it reads now."""
    if text in listed:
        return listed
    before = listed.find(text[:FULL])
    if before < 0:  # a text shorter than that was read before, and the page says more now
        starts = [0, *(gap.end() for gap in re.finditer("\n\n", listed))]
        before = next((at for at in starts if text.startswith(listed[at:])), len(listed))
    listed = listed[:before].rstrip()
    joined = "\n\n".join(part for part in (listed, text) if part)
    return joined if len(joined) <= MOST else joined[: MOST - 1].rstrip() + "…"


def from_page(page: str) -> str:
    """The first JobPosting description in the page's JSON-LD, as text, with the responsibilities and
    qualifications it keeps apart (Meta's); "" when there's none."""
    for block in LD_JSON.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for posting in job_postings(data):
            text = strip(str(posting.get("description") or ""))
            if text:
                return _with_parts(text, posting)
    return ""


def _with_parts(text: str, posting: dict[str, Any]) -> str:
    """The description, then each part JSON-LD has a field of its own for, under its heading, unless the
    description already says it: most sites fill the fields from the same text."""
    said = _letters(text)
    for field in ("responsibilities", "qualifications"):
        part = posting.get(field)
        about = strip(part) if isinstance(part, str) else ""
        if about and _letters(about)[:150] not in said:
            text = f"{text}\n\n{field.capitalize()}\n{about}"
    return text


def _letters(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


def _from_box(url: str, page: str) -> str:
    """The description a job site without JSON-LD writes into its page, as text; "" when there's none."""
    host = urlparse(url).netloc.lower().removeprefix("www.")
    if host == "fitzii.com":
        return _fitzii(page)
    if host == "amazon.jobs":
        return "\n\n".join(_box_text(_inside(page, at.end(), "div")) for at in _AMAZON_SECTION.finditer(page))
    if host in ("lifeattiktok.com", "joinbytedance.com", "jobs.bytedance.com"):
        # The text is plain, written with its own line breaks, so it isn't flattened like a box's HTML.
        headed = _HEADED.findall(page) or _TIKTOK_PART.findall(page)
        parts = (f"{strip(heading)}\n{strip(text)}" for heading, text in headed)
        return "\n\n".join(part for part in parts if part.strip())
    if host == "jobbank.gc.ca":
        return _jobbank(page)
    if host.endswith("greenhouse.io"):
        box = _GREENHOUSE_BOX.search(page)
        return _box_text(_inside(page, box.end(), "div")) if box else ""
    if host == "ats.rippling.com":
        return _rippling(page)
    if host == "jobs.apple.com":
        return _apple(page)
    if host.endswith((".ultipro.com", ".ultipro.ca", ".rec.pro.ukg.net")):
        return _ultipro(page)
    if host == "recruiting.paylocity.com":
        return _paylocity(page)
    if host == "comeet.com":
        return _comeet(page)
    if host == "jobs.dayforcehcm.com":
        return _dayforce(page)
    if host.endswith(".applytojob.com"):
        box = _JAZZHR_BOX.search(page)
        return _box_text(_inside(page, box.end(), "div")) if box else ""
    if host.endswith(".yello.co"):
        box = _YELLO_BOX.search(page)
        return _box_text(_inside(page, box.end(), "section")) if box else ""
    if host.endswith(".avature.net") or host == "jobs.siemens.com":
        return _labelled(page, _AVATURE_LABELLED, "div") or _avature_unlabelled(page)
    if host.endswith(".breezy.hr"):
        box = _BREEZY_BOX.search(page)
        return _box_text(_inside(page, box.end(), "div")) if box else ""
    if host.endswith(".taleo.net"):
        return _taleo(page)
    if host == "higher.gs.com":
        return _goldman(page)
    if host == "google.com":
        parts = ((strip(heading), _box_text(about)) for heading, about in _GOOGLE_PART.findall(page))
        return "\n\n".join(f"{heading}\n{about}" for heading, about in parts if about)
    if host in _BOXES:
        box = _BOXES[host].search(page)
        return _box_text(_inside(page, box.end(), "div")) if box else ""
    return _successfactors(page)


def _successfactors(page: str) -> str:
    box = _SUCCESSFACTORS_BOX.search(page)
    if box is not None:
        return _box_text(_inside(page, box.end(), "span"))
    boxes = _SUCCESSFACTORS_PARTS.finditer(page)
    parts = [_box_text(_inside(page, box.end(), "span")) for box in boxes]
    return "\n\n".join(part for part in parts if part) or _labelled(page, _SUCCESSFACTORS_LABELLED, "span")


def _labelled(page: str, label: re.Pattern[str], tag: str) -> str:
    """The boxes, each the `tag` that `label` ends at, whose label says they describe the job."""
    boxes = [box for box in label.finditer(page) if _DESCRIBES.search(box[1])]
    return "\n\n".join(text for text in (_box_text(_inside(page, box.end(), tag)) for box in boxes) if text)


def _avature_unlabelled(page: str) -> str:
    boxes = (_box_text(_inside(page, box.end(), "div")) for box in _AVATURE_VALUE.finditer(page))
    return "\n\n".join(text for text in boxes if len(text) >= _A_FACT)


def _taleo(page: str) -> str:
    data = _TALEO_DATA.search(page)
    if data is None:
        return ""
    parts = dict.fromkeys(_TALEO_PART.findall(data[1]))  # each once, in the page's order
    texts = (_box_text(unquote(re.sub(r"\\(.)", r"\1", part))) for part in parts)
    return "\n\n".join(text for text in texts if text)


def _goldman(page: str) -> str:
    data = _NEXT_DATA.search(page)
    if data is None:
        return ""
    try:
        return _joined(json.loads(data[1])["props"]["pageProps"]["role"]["descriptionHtml"])
    except (ValueError, LookupError, TypeError):
        return ""


def _comeet(page: str) -> str:
    """Comeet's page data: each part of the posting under the name its company gave it."""
    data = _COMEET_DATA.search(page)
    if data is None:
        return ""
    try:
        details = json.JSONDecoder().raw_decode(page, data.end())[0]["custom_fields"]["details"]
        parts = [(strip(str(part["name"])), strip(str(part["value"] or ""))) for part in details]
    except (ValueError, LookupError, TypeError):
        return ""
    return "\n\n".join(f"{name}\n{text}" for name, text in parts if text)


def _dayforce(page: str) -> str:
    data = _NEXT_DATA.search(page)
    if data is None:
        return ""
    try:
        content = json.loads(data[1])["props"]["pageProps"]["jobData"]["jobPostingContent"]
        keys = ("jobDescriptionHeader", "jobDescription", "jobDescriptionFooter")
        return _joined(*(content.get(key) for key in keys))
    except (ValueError, LookupError, TypeError, AttributeError):
        return ""


def _jobbank(page: str) -> str:
    """Job Bank's hidden description is plain text with its own line breaks, its entities escaped again for
    each site the posting passed through (&amp;amp;nbsp;)."""
    box = _JOBBANK_BOX.search(page)
    if box is None:
        return ""
    text = box[1]
    for _ in range(4):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    lines = (" ".join(line.replace("\xa0", " ").split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _rippling(page: str) -> str:
    data = _NEXT_DATA.search(page)
    if data is None:
        return ""
    try:
        post = json.loads(data[1])["props"]["pageProps"]["apiData"]["jobPost"]
    except (ValueError, LookupError, TypeError):
        return ""
    about = cast(dict[str, Any], post).get("description") if isinstance(post, dict) else None
    if isinstance(about, dict):
        return _joined(*cast(dict[str, Any], about).values())
    return _joined(about)


def _paylocity(page: str) -> str:
    """The Description box as it is, then the Requirements box under its heading."""
    parts: list[str] = []
    for part in _PAYLOCITY_PART.finditer(page):
        text = _box_text(_inside(page, part.end(), "div"))
        if text:
            heading = part[1].strip().capitalize()
            parts.append(text if heading == "Description" else f"{heading}\n{text}")
    return "\n\n".join(parts)


def _ultipro(page: str) -> str:
    data = _ULTIPRO_DATA.search(page)
    if data is None:
        return ""
    try:
        posting, _ = json.JSONDecoder().raw_decode(page, data.end())
    except ValueError:
        return ""
    return _joined(cast(dict[str, Any], posting).get("Description")) if isinstance(posting, dict) else ""


def _apple(page: str) -> str:
    """Apple's page data: the summary and description, then the qualifications under their own headings."""
    data = _APPLE_DATA.search(page)
    if data is None:
        return ""
    try:
        job = _apple_job(json.loads(json.loads(data[1])))
    except (ValueError, TypeError):
        return ""
    if job is None:
        return ""
    headed = (
        ("Minimum qualifications", job.get("minimumQualifications")),
        ("Preferred qualifications", job.get("preferredQualifications")),
        ("Responsibilities", job.get("responsibilities")),
    )
    parts = [job.get("jobSummary"), job.get("description")]
    parts += [f"{heading}\n{text}" for heading, text in headed if isinstance(text, str) and text.strip()]
    return _joined(*parts)


def _apple_job(node: Any) -> dict[str, Any] | None:
    """The first `jobsData` in Apple's page data."""
    if isinstance(node, dict):
        found = cast(dict[str, Any], node)
        if isinstance(found.get("jobsData"), dict):
            return cast(dict[str, Any], found["jobsData"])
        node = list(found.values())
    if isinstance(node, list):
        for item in cast(list[Any], node):
            job = _apple_job(item)
            if job is not None:
                return job
    return None


def _fitzii(page: str) -> str:
    """Fitzii writes the description in its `description` box, after a "Description:" label."""
    start = _FITZII_BOX.search(page)
    if start is None:
        return ""
    inside = _FITZII_LABEL.sub("", _inside(page, start.end(), "div"), count=1)
    # The page drops its own line breaks once it loads: kept, they'd put a blank line between every two.
    return _box_text(re.sub(r"(?i)<br\s*/?>", "", inside))


def _inside(page: str, at: int, tag: str) -> str:
    """What's inside the `tag` element whose opening tag ends at `at`: to its own closing tag, past the
    ones nested in it, or to the page's end."""
    depth = 1
    for found in re.finditer(rf"<(/?){tag}\b[^>]*>", page[at:], re.I):
        depth += -1 if found.group(1) else 1
        if depth == 0:
            return page[at : at + found.start()]
    return page[at:]


def boards_in(markup: str) -> tuple[tuple[SourceKind, str], ...]:
    """The company boards jobbot reads (GROWN_KINDS) that this HTML links to, each once, in the order they
    come: a link itself, or the address a redirect carries in its url parameter (LinkedIn's)."""
    text = markup
    for _ in range(4):  # Job Bank escapes its entities again for each site a posting passed through
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    found: dict[tuple[SourceKind, str], None] = {}
    for link in _LINK.findall(text):
        query: dict[str, list[str]] = parse_qs(urlparse(str(link)).query)
        carried = [value for values in query.values() for value in values]
        for address in (str(link), *carried):
            board = from_url(address.rstrip(".,;:"))
            if board is not None and board[0] in GROWN_KINDS:
                found[board] = None
    return tuple(found)


def _box_text(html: str) -> str:
    """A box's HTML as text. A line ending in its HTML is only a space: kept, it would split a sentence."""
    return strip(re.sub(r"\s+", " ", html.replace("&nbsp;", " ")))


def job_postings(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, list):
        for item in cast(list[Any], node):
            yield from job_postings(item)
    elif isinstance(node, dict):
        found = cast(dict[str, Any], node)
        kind = found.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            yield found
        for key in ("@graph", "mainEntity"):
            if key in found:
                yield from job_postings(found[key])


def _joined(*parts: Any) -> str:
    return "\n".join(text for text in (strip(str(part or "")) for part in parts) if text)


def _direct(url: str) -> Ask | None:
    """How to ask a job site whose page has nothing jobbot can read (built in the browser, or behind a
    sign-in), in place of the page; None for every other site."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host == "apply.careers.microsoft.com" and len(parts) >= 3 and parts[-2] == "job":
        position = quote(parts[-1])
        api = (
            "https://apply.careers.microsoft.com/api/pcsx/position_details"
            f"?position_id={position}&domain=microsoft.com&hl=en"
        )
        return lambda http: _joined(
            http.get_json(api, what=f"Microsoft job {position}")["data"].get("jobDescription")
        )
    tesla_job = re.search(r"(\d+)$", parts[-1]) if parts else None
    if host in ("tesla.com", "www.tesla.com") and "job" in parts[:-1] and tesla_job is not None:
        api = f"https://www.tesla.com/cua-api/careers/job/{tesla_job[1]}"

        def tesla(http: Http) -> str:
            posting = http.get_json(api, what=f"Tesla job {tesla_job[1]}")
            keys = ("jobDescription", "jobResponsibilities", "jobRequirements", "jobCompensationAndBenefits")
            return _joined(*(posting.get(key) for key in keys))

        return tesla
    dover_job = re.search(rf"/({_UUID})/?$", parsed.path, re.I)
    if host in ("jobs.dover.com", "app.dover.com") and dover_job is not None:
        api = f"https://app.dover.com/api/v1/inbound/application-portal-job/{dover_job[1]}"
        return lambda http: _joined(
            http.get_json(api, what=f"Dover job {dover_job[1]}").get("user_provided_description")
        )
    if host.endswith(".bamboohr.com") and len(parts) == 2 and parts[0] == "careers" and parts[1].isdigit():
        api = f"https://{host}/careers/{parts[1]}/detail"
        return lambda http: _joined(
            http.get_json(api, what=f"BambooHR job {parts[1]}")["result"]["jobOpening"].get("description")
        )
    asked = parse_qs(parsed.query)
    company, job = asked.get("cid", [""])[0], asked.get("jobId", [""])[0]
    if host == "workforcenow.adp.com" and company and job:
        api = (
            "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1"
            f"/job-requisitions/{quote(job)}?cid={quote(company)}&lang=en_US&locale=en_US"
        )
        return lambda http: _joined(http.get_json(api, what=f"ADP job {job}").get("requisitionDescription"))
    if host == "careers.ibm.com" and job.isdigit():  # its pages are behind a bot check (sources/ibm.py)
        return lambda http: job_text(http, int(job), f"IBM job {job}") or ""
    return None


def _api(url: str) -> Ask | None:
    """How to ask the job site behind `url` for its posting, or None when it isn't one jobbot knows."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host.endswith("greenhouse.io") and "jobs" in parts[1:-1]:
        at = parts.index("jobs")
        board, job = quote(parts[at - 1]), quote(parts[at + 1])
        api = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job}"
        return lambda http: _joined(http.get_json(api, what=f"Greenhouse posting {job}")["content"])
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(parts) >= 2:
        org, job = quote(parts[0]), quote(parts[1])
        api = f"https://api.{host.removeprefix('jobs.')}/v0/postings/{org}/{job}"

        def lever(http: Http) -> str:
            posting = http.get_json(api, what=f"Lever posting {job}")
            lists = cast(list[dict[str, Any]], posting.get("lists") or [])
            headed = (part for item in lists for part in (item.get("text"), item.get("content")))
            return _joined(posting.get("description"), *headed, posting.get("additional"))

        return lever
    if host == "jobs.smartrecruiters.com" and len(parts) >= 2:
        company, job = quote(parts[0]), quote(parts[1].split("-")[0])
        api = f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{job}"

        def smartrecruiters(http: Http) -> str:
            sections = http.get_json(api, what=f"SmartRecruiters posting {job}")["jobAd"]["sections"]
            return _joined(*(section.get("text") for section in sections.values()))

        return smartrecruiters
    if host.endswith(".oraclecloud.com") and "sites" in parts[:-1] and "job" in parts[:-1]:
        site, job = quote(parts[parts.index("sites") + 1]), quote(parts[parts.index("job") + 1])
        api = (
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder=ById;Id=%22{job}%22,siteNumber={site}"
        )

        def oracle(http: Http) -> str:
            items = http.get_json(api, what=f"Oracle posting {job}")["items"]
            if not items:
                return ""
            item = items[0]
            keys = ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")
            return _joined(*(item.get(key) for key in keys))

        return oracle
    if host == "apply.workable.com" and len(parts) >= 3 and parts[1] == "j":
        account, job = quote(parts[0]), quote(parts[2])
        api = f"https://apply.workable.com/api/v2/accounts/{account}/jobs/{job}"

        def workable(http: Http) -> str:
            posting = http.get_json(api, what=f"Workable posting {job}")
            return _joined(posting.get("description"), posting.get("requirements"), posting.get("benefits"))

        return workable
    return None
