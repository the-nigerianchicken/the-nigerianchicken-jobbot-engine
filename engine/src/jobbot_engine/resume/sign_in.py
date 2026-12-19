"""Whose Claude a resume is made with.

The app sends the Claude connected in Settings → Claude with each resume that asks Claude something: the
owner's subscription (the token `claude setup-token` printed) or a person's own API key. The resume loop sets
it here for that one resume, and every Claude call made for it runs on it. Unset, Claude Code uses whatever
it's signed in to where it runs. Kept apart from make.py, which needs the resume extra (pyyaml), so the loop
can set it without.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

#: The Claude sign-in for the resume being made, or None.
SIGN_IN: ContextVar[str | None] = ContextVar("sign_in", default=None)

#: What a sign-in from `claude setup-token` (or any Anthropic key) looks like, and what's logged in its place.
_SIGN_IN = re.compile(r"sk-ant-[A-Za-z0-9_-]+")
HIDDEN = "sk-ant-…"


def hidden(text: str) -> str:
    """`text` with any Claude sign-in in it taken out."""
    return _SIGN_IN.sub(HIDDEN, text)


def hide() -> None:
    """Take any Claude sign-in out of every log line from now on, a failure's traceback included.

    The engine's log is kept by the app for 30 days, and a sign-in can reach it in an error's words: a job the
    contract check refused is quoted whole, and Claude Code can echo what it was given. The line is finished
    (its arguments put in, its traceback written) when it's made, so every handler gets it without one.
    """
    made = logging.getLogRecordFactory()
    if not isinstance(made, _Hiding):
        logging.setLogRecordFactory(_Hiding(made))


class _Hiding:
    """Makes log lines as `made` does, with any sign-in taken out."""

    def __init__(self, made: Callable[..., logging.LogRecord]) -> None:
        self.made = made

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        line = self.made(*args, **kwargs)
        # A line whose arguments don't fit is left as it is: logging reports it when it's written, as ever.
        with contextlib.suppress(Exception):
            line.msg, line.args = hidden(line.getMessage()), None
        if line.exc_info:
            line.exc_text = hidden(logging.Formatter().formatException(line.exc_info))
        return line
