"""Who hears the resume helper's reply as Claude writes it, and who is told the step a new resume is on.

The resume loop sets HEARD for a message to the helper, so the reply so far goes to the app about once a
second and the page shows it growing. Unset, Claude's answer is waited for whole. It sets STEP for a new
resume, so the page says where it is: reading the job, picking experience, writing, fitting the page or
checking. Kept apart from make.py, which needs the resume extra (pyyaml), so the loop can set them without it.
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar

#: Given the reply as far as Claude has written it, each time it grows.
HEARD: ContextVar[Callable[[str], None] | None] = ContextVar("heard", default=None)

#: Told each step a new resume moves to: reading, picking, writing, fitting or checking.
STEP: ContextVar[Callable[[str], None] | None] = ContextVar("step", default=None)
