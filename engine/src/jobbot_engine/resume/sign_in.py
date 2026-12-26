"""Whose AI a resume is made with.

The app sends the AI connected in Settings → AI with each resume that asks it something: the owner's Claude
subscription (the token `claude setup-token` printed) or a person's own API key for Anthropic, an
OpenAI-compatible provider or Gemini, with the model and effort picked there. The resume loop sets it here for
that one resume, and every call made for it runs on it. Unset, Claude Code uses whatever it's signed in to
where it runs. Kept apart from make.py, which needs the resume extra (pyyaml), so the loop
can set it without.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

#: The AI for the resume being made (the resume-job contract's `ai`: kind, key, and maybe base_url, model and
#: effort), or None.
SIGN_IN: ContextVar[dict[str, Any] | None] = ContextVar("sign_in", default=None)

#: What a sign-in from `claude setup-token` (or any Anthropic key) looks like, and what's logged in its place.
_SIGN_IN = re.compile(r"sk-ant-[A-Za-z0-9_-]+")
HIDDEN = "sk-ant-…"
#: What other providers' keys look like: OpenAI's and those like it (sk-, sk-proj-, sk-or-v1-), Groq's, xAI's
#: and Google's.
_KEYS = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{16,}|xai-[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{20,})"
)
KEY = "[key]"


def hidden(text: str) -> str:
    """`text` with any sign-in or API key in it taken out: every shape a key comes in, and the key of the
    resume being made, whatever its shape."""
    text = _KEYS.sub(KEY, _SIGN_IN.sub(HIDDEN, text))
    key = str((SIGN_IN.get() or {}).get("key") or "")
    return text.replace(key, KEY) if len(key) >= 8 else text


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
