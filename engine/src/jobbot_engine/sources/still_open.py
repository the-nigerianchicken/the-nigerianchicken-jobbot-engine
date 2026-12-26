"""Whether a job's own site says it's still open, for a posting whose GitHub list dropped it.

A list drops a row for its own reasons, not only because the job closed: on 2026-12-15 and 16 one retired
rows as duplicates of others it kept, and jobbot marked the jobs closed while their sites went on taking
applications. So the site is asked, and only a clear answer counts: the job's record in the site's own API
(Workday, Greenhouse, Lever, SmartRecruiters, Workable, Oracle), or a page that holds the posting as
JSON-LD, which sites write for search engines and take away when the job closes.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlparse

from jobbot_engine.model import parse_stamp
from jobbot_engine.sources.describe import LD_JSON, WORKERS, job_postings, workday_api
from jobbot_engine.sources.http import Http, NotThere, OutOfTime, Refused, SourceError

log = logging.getLogger(__name__)

# What a site said: open or not, that it didn't answer (down, or turning the run away), or None when the
# run's time ran out before it was asked.
Said = bool | SourceError | None

# Workday's sites are all one host with its boards, which are read beside this (scheduler/run.py
# WORKDAY_WORKERS), so one is asked at a time across every list.
_WORKDAY_GATE = threading.Lock()

_OWN_HOST = re.compile(r"^https://[^./]+\.(wd\d+)\.myworkdayjobs\.com/")


def still_open(http: Http, url: str, now: datetime) -> bool:
    """Whether the job's site clearly says it's open. A site that answers without saying so counts as closed,
    as the list says; one that doesn't answer raises its SourceError."""
    try:
        api = workday_api(url)
        if api is not None:
            # Asked at the host a data center's tenants share, as their boards are (sources/workday.py parts).
            api = _OWN_HOST.sub(r"https://\1.myworkdaysite.com/", api)
            record = _object(http.get_json(api, what="the Workday job's record"))
            info = _object(record.get("jobPostingInfo"))
            return info.get("posted") is True and info.get("canApply") is not False
        said = _by_api(http, url)
        if said is not None:
            return said
        _, page = http.get_page(url)
    except (NotThere, Refused):
        return False
    return any(_taking(posting, now) for posting in _in_page(page))


def ask_all(http: Http, urls: list[str], now: datetime, stop_by: float) -> list[Said]:
    """`still_open` of each link, WORKERS at once and Workday's one by one, until time.monotonic() `stop_by`.
    One asked and still not answering by then didn't answer; one never asked is None."""
    begun: set[int] = set()

    def one(n: int, url: str) -> Said:
        gate = _WORKDAY_GATE if workday_api(url) is not None else None
        if gate is not None and not gate.acquire(timeout=max(0.0, stop_by - time.monotonic())):
            return None
        try:
            if time.monotonic() >= stop_by:
                return None
            begun.add(n)
            return still_open(http, url, now)
        except OutOfTime:
            return None
        except SourceError as error:
            return error
        except Exception:  # an answer jobbot misread says nothing clear
            log.exception("couldn't tell whether %s is open", url)
            return False
        finally:
            if gate is not None:
                gate.release()

    if not urls:
        return []
    # Not a with block: its end waits for every page, and one still answering at `stop_by` is left behind.
    pool = ThreadPoolExecutor(min(WORKERS, len(urls)))
    asked = [pool.submit(one, n, url) for n, url in enumerate(urls)]
    wait(asked, timeout=max(0.0, stop_by - time.monotonic()))
    pool.shutdown(wait=False, cancel_futures=True)
    slow = SourceError("the job's site took too long to answer")
    return [
        f.result() if f.done() and not f.cancelled() else slow if n in begun else None
        for n, f in enumerate(asked)
    ]


def _by_api(http: Http, url: str) -> bool | None:
    """What the job site's own API says, or None for a link to no site it knows."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    parts = [quote(part) for part in parsed.path.split("/") if part]
    held = parse_qs(parsed.query).get("gh_jid", [""])[0]
    if held.isdigit() and not host.endswith("greenhouse.io"):
        # A company's own page holding a Greenhouse job, which Greenhouse leads to the board of.
        final, _ = http.get_page(f"https://boards.greenhouse.io/embed/job_app?token={held}")
        board = parse_qs(urlparse(final).query).get("for", [""])[0]
        if not board:
            return False
        host, parts = "greenhouse.io", [quote(board), "jobs", held]
    if host.endswith("greenhouse.io") and "jobs" in parts[1:-1]:
        at = parts.index("jobs")
        api = f"https://boards-api.greenhouse.io/v1/boards/{parts[at - 1]}/jobs/{parts[at + 1]}"
        return bool(_object(http.get_json(api, what="the Greenhouse job")).get("id"))
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and len(parts) >= 2:
        api = f"https://api.{host.removeprefix('jobs.')}/v0/postings/{parts[0]}/{parts[1]}"
        return bool(_object(http.get_json(api, what="the Lever job")).get("id"))
    if host == "jobs.smartrecruiters.com" and len(parts) >= 2:
        job = parts[1].split("-")[0]
        api = f"https://api.smartrecruiters.com/v1/companies/{parts[0]}/postings/{job}"
        # Its record outlives the job, marked no longer active.
        return _object(http.get_json(api, what="the SmartRecruiters job")).get("active") is True
    if host == "apply.workable.com" and len(parts) >= 3 and parts[1] == "j":
        api = f"https://apply.workable.com/api/v2/accounts/{parts[0]}/jobs/{parts[2]}"
        return _object(http.get_json(api, what="the Workable job")).get("state") == "published"
    if host.endswith(".oraclecloud.com") and "sites" in parts[:-1] and "job" in parts[:-1]:
        site, job = parts[parts.index("sites") + 1], parts[parts.index("job") + 1]
        api = (
            f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
            f"?expand=all&onlyData=true&finder=ById;Id=%22{job}%22,siteNumber={site}"
        )
        return bool(_object(http.get_json(api, what="the Oracle job")).get("items"))
    return None


def _in_page(page: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for block in LD_JSON.findall(page):
        try:
            found += job_postings(json.loads(block.strip(), strict=False))
        except ValueError:
            continue
    return found


def _taking(posting: dict[str, Any], now: datetime) -> bool:
    """Whether a page's posting still takes applications: the day it gives as its last isn't past."""
    until = str(posting.get("validThrough") or "")
    try:
        last = parse_stamp(until[:10] + "T23:59:59Z") if until else None
    except ValueError:
        return True
    return last is None or last >= now


def _object(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}
