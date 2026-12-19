"""The resume loop, run by the resume workflow on GitHub when the app asks for one.

It takes each resume the app has queued, oldest first, makes it in a folder of its own, and answers done or
failed in plain words. One resume going wrong never stops the rest. Once none are left it keeps looking every
couple of seconds while someone has a resume open, so a message to the resume helper is answered in seconds
rather than after the machine starts again; with nobody there it stops a minute after the last one, and in any
case before the workflow's time runs out.
"""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from jobbot_engine.api_client.client import ApiError, ContractError
from jobbot_engine.resume.heard import HEARD, STEP
from jobbot_engine.resume.sign_in import SIGN_IN

if TYPE_CHECKING:
    from jobbot_engine.resume.make import Ask

log = logging.getLogger(__name__)

Make = Callable[[dict[str, Any], "Ask", Path], dict[str, Any]]


class Api(Protocol):
    """What the loop needs of the app: the next resume (and whether someone is there), the helper's reply as
    it grows, the step a new one is on, and answering one."""

    def resume_job(self) -> dict[str, Any]: ...

    def answer_resume(self, resume_id: str, answer: dict[str, Any]) -> None: ...

    def reply_so_far(self, resume_id: str, answer: str) -> None: ...

    def resume_step(self, resume_id: str, step: str) -> None: ...


#: How often it looks for work while it waits, in seconds.
POLL = 2.0
#: How long it waits for more work with nobody there.
WAIT = 60.0
#: How long it takes work at most: the workflow stops it at 60 minutes, which leaves the setup and a resume
#: taken at the last moment (Claude has 10 minutes for one) time to finish.
MOST = 40 * 60.0


def serve(
    api: Api,
    ask: Ask,
    make: Make | None = None,
    *,
    wait: float = WAIT,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Make every queued resume, and those queued while someone is there; the number answered or tried."""
    if make is None:
        # Imported here: it needs the resume extra (pyyaml), which the engine's runs don't install.
        from jobbot_engine.resume.make import make as make_one

        make = make_one
    tried = 0
    started = last = clock()
    while clock() - started < MOST:
        try:
            job = api.resume_job()
        except (ApiError, ContractError) as error:
            # One look failing (the app busy for a moment) doesn't end the run: it looks again.
            log.error("Couldn't look for resumes: %s", error)
            sleep(POLL)
            continue
        work = job["resume"]
        if work is None:
            if not job.get("stay") and clock() - last >= wait:
                break
            sleep(POLL)
            continue
        tried += 1
        # A message to the helper: its reply goes to the app as Claude writes it, so the page shows it grow.
        token = HEARD.set(_teller(api, work["id"]) if work.get("ask") else None)
        # A new resume: the page says the step it's on. An edit takes seconds, and a message has its reply.
        new = not work.get("ask") and not (work.get("page") and work.get("build"))
        stepped = STEP.set(_stepper(api, work["id"]) if new else None)
        # His Claude, for this resume only. Nothing prints it: the engine's output is the log the app keeps
        # (resume.sh sends it there, off the public page), and sign_in.hide() takes it out of every line.
        signed = SIGN_IN.set(work.get("claude"))
        with tempfile.TemporaryDirectory(prefix="resume-") as folder:
            try:
                answer = make(work, ask, Path(folder))
            except Exception as error:
                log.exception("Resume %s went wrong", work["id"])
                answer = {
                    "status": "failed",
                    "file_name": None,
                    "pdf": None,
                    "notes": None,
                    "error": f"Making it went wrong ({type(error).__name__})",
                }
            finally:
                HEARD.reset(token)
                STEP.reset(stepped)
                SIGN_IN.reset(signed)
        try:
            api.answer_resume(work["id"], answer)
        except (ApiError, ContractError) as error:
            log.error("Resume %s wasn't answered: %s", work["id"], error)
        last = clock()
    return tried


def _teller(api: Api, resume_id: str) -> Callable[[str], None]:
    """What passes the helper's reply so far to the app. The app refusing it (the message went stale) or being
    busy for a moment never stops the reply: the whole of it comes once Claude is done."""

    def tell(so_far: str) -> None:
        # Cut to what the page shows here, after his details went back in, which can make it longer. Why it
        # wasn't taken is logged without its words, which hold his details.
        try:
            api.reply_so_far(resume_id, so_far[:1000])
        except ApiError as error:
            log.warning("Resume %s: the reply so far wasn't taken (%s)", resume_id, error.status)
        except ContractError:
            log.warning("Resume %s: the reply so far wasn't taken: it doesn't fit the contract", resume_id)

    return tell


def _stepper(api: Api, resume_id: str) -> Callable[[str], None]:
    """What tells the app each step a new resume moves to, once. The app refusing one (it went stale) or being
    busy for a moment never stops the resume."""
    told: list[str] = []

    def tell(step: str) -> None:
        if told and told[-1] == step:
            return
        told.append(step)
        try:
            api.resume_step(resume_id, step)
        except (ApiError, ContractError) as error:
            log.warning("Resume %s: the step %s wasn't taken (%s)", resume_id, step, error)

    return tell
