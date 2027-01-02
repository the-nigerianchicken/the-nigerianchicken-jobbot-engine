"""Best match: how well each posting in someone's New fits what they're looking for.

What they're looking for comes in the config (`looking_for`, which the app builds from their settings and
profile). It, asked as a search, and each posting (its title, company, place and the part of its description
about the role) are turned into meaning vectors by the app's Workers AI (Qwen3, POST /engine/embed); a
posting's vector is made once for its content and kept. A posting's fit is how far its likeness to what
they're looking for is from their average, in standard deviations, rounded to a tenth and held to 3 either
way, with a little more for a company they follow. A fit goes to the app (POST /engine/fits) only when it
changed, so New's order costs a write a posting, not one a run.

On his 49 applied jobs, ordering New by found time plus two days a point of fit put them in the top 1.4% of a
day's New and 6.9% of a week's (bge-small on the description's first 1,500 characters: 3.3% and 11.4%;
Newest: 4% and 17%).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from array import array
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from jobbot_engine.api_client.client import ApiClient, ApiError
from jobbot_engine.model import Posting
from jobbot_engine.names import follows_any
from jobbot_engine.scheduler.role_text import role_text
from jobbot_engine.store.db import Store

log = logging.getLogger(__name__)

SIZE = 1024  # numbers in a vector from Qwen3; vectors kept from an older model are made again
QUERY = "Instruct: Given what a student is looking for, find job postings that fit them\nQuery: "
EMBED_EACH = 50  # texts in one request to the app, the most it takes
EMBED_MOST = 500  # postings a run asks vectors for: a first run's New is done over a few runs
SEND_EACH = 100
FOLLOWED = 0.03  # a followed company's posting counts this much likelier, about half a standard deviation
LEAST = 30  # postings scored before an average means anything
MOST_FIT = 3.0
STRONG_FIT = 1.0  # the app labels a fit this high "Strong fit"
MOVED = 0.3  # a sent fit goes again only when it moved this much, or across STRONG_FIT
TEXT_MOST = 2000
DESCRIPTION_MOST = 1500
_SCALE = 32767


def posting_text(posting: Posting) -> str:
    """What a posting's vector is made from: its title, company, place and the part of its description about
    the role (role_text.py), up to DESCRIPTION_MOST characters of it."""
    description = role_text(posting.description)[:DESCRIPTION_MOST]
    parts = (posting.title, posting.company, posting.location or "", description)
    return ". ".join(part.strip() for part in parts if part and part.strip())[:TEXT_MOST]


def pack(vector: Sequence[float]) -> bytes:
    return array("h", (max(-_SCALE, min(_SCALE, round(x * _SCALE))) for x in vector)).tobytes()


def unpack(data: bytes) -> array[int]:
    vector = array("h")
    vector.frombytes(data)
    return vector


def likeness(a: Sequence[int], b: Sequence[int]) -> float:
    """The cosine of two packed unit vectors."""
    return sum(x * y for x, y in zip(a, b, strict=True)) / (_SCALE * _SCALE)


def fits_of(raw: Mapping[str, float]) -> dict[str, float]:
    """Each likeness as standard deviations from their average, a tenth at a time, within ±3. None until there
    are enough to tell what's average for this person."""
    if len(raw) < LEAST:
        return {}
    mean = sum(raw.values()) / len(raw)
    spread = math.sqrt(sum((v - mean) ** 2 for v in raw.values()) / len(raw))
    if spread == 0:
        return {posting_id: 0.0 for posting_id in raw}
    return {
        posting_id: round(max(-MOST_FIT, min(MOST_FIT, (v - mean) / spread)), 1) + 0.0
        for posting_id, v in raw.items()
    }


def to_send(sent: Mapping[str, float], fits: Mapping[str, float]) -> dict[str, float]:
    """The fits worth sending: new ones, and ones that moved enough to change New's order or its label. Each
    run shifts the average a little, and every fit sent is a database write, so small moves stay here."""
    out: dict[str, float] = {}
    for posting_id, fit in fits.items():
        was = sent.get(posting_id)
        if was is None or abs(fit - was) >= MOVED - 1e-9 or (fit >= STRONG_FIT) != (was >= STRONG_FIT):
            out[posting_id] = fit
    return out


class _Embedder:
    """Vectors from the app, at most EMBED_MOST postings' worth a run, until the time is up."""

    def __init__(self, api: ApiClient, until: float) -> None:
        self.api, self.until, self.left = api, until, EMBED_MOST

    def __call__(self, texts: list[str]) -> list[list[float]]:
        return self.api.embed(texts)

    def has_time(self) -> bool:
        return self.left > 0 and time.monotonic() < self.until


def _wanted(user: Mapping[str, Any], store: Store, embed: _Embedder) -> array[int] | None:
    """The vector of what this person is looking for, asked as a search, made again only when it changed or
    was made by an older model."""
    text = (QUERY + user["looking_for"])[:TEXT_MOST]
    digest = hashlib.sha256(text.encode()).hexdigest()
    key = f"looking_for:{user['user_id']}"
    kept = store.get_meta(key)
    if kept is not None:
        saved = json.loads(kept)
        data = bytes.fromhex(saved["vector"])
        if saved.get("digest") == digest and len(data) == 2 * SIZE:
            return unpack(data)
    if not embed.has_time():
        return None
    vector = pack(embed([text])[0])
    store.set_meta(key, json.dumps({"digest": digest, "vector": vector.hex()}))
    return unpack(vector)


def _fill(store: Store, embed: _Embedder, rows: Sequence[Any]) -> dict[str, array[int]]:
    """These postings' vectors, asking while there's time for those missing, made for older content or made by
    an older model."""
    kept = {
        pid: (made_for, data)
        for pid, (made_for, data) in store.vectors([row["posting_id"] for row in rows]).items()
        if len(data) == 2 * SIZE
    }
    vectors = {pid: unpack(data) for pid, (_made_for, data) in kept.items()}
    stale = [
        row["posting_id"] for row in rows if kept.get(row["posting_id"], ("",))[0] != row["content_hash"]
    ]
    for at in range(0, len(stale), EMBED_EACH):
        if not embed.has_time():
            break
        batch = list(store.postings(stale[at : at + min(EMBED_EACH, embed.left)]))
        if not batch:
            continue
        embed.left -= len(batch)
        made = embed([posting_text(p) for p in batch])
        packed = [(p.id, p.content_hash, pack(v)) for p, v in zip(batch, made, strict=True)]
        store.keep_vectors(packed)
        vectors.update({pid: unpack(data) for pid, _hash, data in packed})
    return vectors


def _score(user: Mapping[str, Any], store: Store, embed: _Embedder) -> None:
    wanted = _wanted(user, store, embed)
    if wanted is None:
        return
    rows = store.in_new(user["user_id"])
    vectors = _fill(store, embed, rows)
    follows = tuple(f["company"] for f in user.get("follows", []))
    raw: dict[str, float] = {}
    for row in rows:
        vector = vectors.get(row["posting_id"])
        if vector is None:
            continue
        org = row["source_id"].split(":", 1)[1] if ":" in row["source_id"] else ""
        followed = bool(follows) and follows_any(follows, row["company"], org)
        raw[row["posting_id"]] = likeness(wanted, vector) + (FOLLOWED if followed else 0.0)
    sent = store.sent_fits(user["user_id"])
    changed = to_send(sent, fits_of(raw))
    items = sorted(changed.items())
    for at in range(0, len(items), SEND_EACH):
        chunk = dict(items[at : at + SEND_EACH])
        store.enqueue(
            "fits",
            {"user_id": user["user_id"], "fits": [{"posting_id": p, "fit": f} for p, f in chunk.items()]},
        )
        store.fits_sent(user["user_id"], chunk)


def score_new(
    config: Mapping[str, Any],
    store: Store,
    api: ApiClient,
    until: float,
    problem: Callable[[str, str], None],
) -> None:
    """Score each person's New for Best match, until `until`. When the app's AI can't answer (the day's free
    allowance is spent, or it's down) the rest waits for a later run, and New keeps the order it has."""
    embed = _Embedder(api, until)
    for user in config["users"]:
        if not user.get("looking_for") or time.monotonic() >= until:
            continue
        try:
            _score(user, store, embed)
        except ApiError as err:
            problem("api", f"Best match's scores wait for a later run: {err}")
            return
        except Exception:  # one person's scores failing never stops the run
            log.exception("couldn't score New for %s", user["user_id"])
            problem("store", f"Best match couldn't score one person's New: {user['user_id']}")
