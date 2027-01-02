"""Resumes made on an API key: Anthropic, an OpenAI-compatible provider or Gemini, called over plain HTTP.

Each call streams, so the reply is heard and the answer watched as it's written, the same as through Claude
Code. The answer has to fit the JSON Schema it was asked for: a model that writes anything else fails in plain
words, and no answer is guessed at. What goes is what make.py cleaned (placeholders where the person's details
were), checked once more by ask_claude before it's sent here.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

import jsonschema
import requests

from jobbot_engine.resume.sign_in import hidden

if TYPE_CHECKING:
    from jobbot_engine.resume.make import Guard

log = logging.getLogger(__name__)

#: The guard of the resume being made: every call made for it is checked against it before it's sent.
GUARD: ContextVar[Guard | None] = ContextVar("guard", default=None)

ANTHROPIC = "https://api.anthropic.com/v1"
OPENAI = "https://api.openai.com/v1"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
#: The Anthropic API version asked for: the one effort is part of.
ANTHROPIC_VERSION = "2026-10-21"
#: The most an answer may be, in tokens: far past the longest resume's decisions.
MAX_TOKENS = 32000
#: Gemini has no effort, only how many tokens it may think with.
THINKING = {"low": 1024, "medium": 8192, "high": 24576, "xhigh": 24576, "max": 24576}
#: OpenAI's reasoning efforts go to high.
REASONING = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
#: The tool Anthropic is made to answer with, whose input is the answer.
TOOL = "answer"

UNFOLLOWED = "This model couldn't follow the resume format"


def _unmade(reason: str) -> Exception:
    from jobbot_engine.resume.make import Unmade

    return Unmade(reason)


def name(ai: dict[str, Any]) -> str:
    """The provider as the person knows it: its name, or the host it's at."""
    kind = ai["kind"]
    if kind == "openai" and ai.get("base_url"):
        host = urlparse(str(ai["base_url"])).hostname or "The provider"
        return "OpenAI" if host == "api.openai.com" else host
    return {"anthropic": "Anthropic", "openai": "OpenAI", "gemini": "Gemini"}[kind]


# What Anthropic's structured output doesn't take: limits on numbers, strings and arrays. The answer is still
# checked against the whole schema when it's read.
_UNTAKEN = frozenset(
    {
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "uniqueItems",
        "pattern",
    }
)


def _closed(schema: Any) -> Any:
    """`schema` as Anthropic's structured output takes it: without the limits it doesn't take, and with every
    object closed to properties it doesn't name."""
    if isinstance(schema, list):
        return [_closed(s) for s in cast(list[Any], schema)]
    if not isinstance(schema, dict):
        return schema
    out = {k: _closed(v) for k, v in cast(dict[str, Any], schema).items() if k not in _UNTAKEN}
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
    return out


def _request(
    ai: dict[str, Any], system: str, prompt: str, schema: dict[str, Any], plain: bool = False
) -> tuple[str, dict[str, str], dict[str, Any]]:
    """Where the call goes, its headers and its body. `plain` asks an OpenAI-compatible provider for any JSON
    object, with the schema in words, for one that can't be given a schema."""
    kind, key, model, effort = ai["kind"], str(ai["key"]), str(ai["model"]), ai.get("effort")
    if kind == "anthropic":
        body: dict[str, Any] = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "stream": True,
            "system": system,
            "messages": [{"role": "user", "content": prompt}],
            # Structured output, not a forced tool: Sonnet 5.5, Opus 5.5 and Fable 5.1 on refuse one.
            "output_config": {"format": {"type": "json_schema", "schema": _closed(schema)}},
        }
        if effort:
            body["output_config"]["effort"] = effort
        headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION}
        return f"{ANTHROPIC}/messages", headers, body
    if kind == "openai":
        base = str(ai.get("base_url") or OPENAI).rstrip("/")
        words = system
        if plain:
            words += "\n\nThe JSON object fits this JSON Schema:\n" + json.dumps(schema)
            shape: dict[str, Any] = {"type": "json_object"}
        else:
            shape = {"type": "json_schema", "json_schema": {"name": TOOL, "schema": schema, "strict": False}}
        body = {
            "model": model,
            "stream": True,
            "messages": [{"role": "system", "content": words}, {"role": "user", "content": prompt}],
            "response_format": shape,
        }
        if effort:
            body["reasoning_effort"] = REASONING[effort]
        return f"{base}/chat/completions", {"Authorization": f"Bearer {key}"}, body
    config: dict[str, Any] = {"responseMimeType": "application/json", "responseJsonSchema": schema}
    if effort:
        config["thinkingConfig"] = {"thinkingBudget": THINKING[effort]}
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": config,
    }
    url = f"{GEMINI}/models/{model}:streamGenerateContent?alt=sse"
    return url, {"x-goog-api-key": key}, body


def _events(response: Any) -> Iterator[dict[str, Any]]:
    """The JSON events of a server-sent stream, in order."""
    for raw in response.iter_lines():
        line = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            event = json.loads(data)
        except ValueError:
            continue
        if isinstance(event, dict):
            yield cast(dict[str, Any], event)


def _said(response: Any) -> str:
    """What a provider said when it refused a call: its error's message, or its words."""
    try:
        body: Any = response.json()
    except ValueError:
        return str(getattr(response, "text", ""))[:300]
    error: Any = cast(dict[str, Any], body).get("error") if isinstance(body, dict) else body
    if isinstance(error, list) and error:
        error = cast(list[Any], error)[0]
    if isinstance(error, dict):
        return str(cast(dict[str, Any], error).get("message") or json.dumps(error))[:300]
    return str(cast(Any, error))[:300]


def _refused(ai: dict[str, Any], status: int, said: str) -> Exception:
    """A call the provider refused, in plain words, never with the key in them."""
    who, said = name(ai), hidden(said)
    lower = said.lower()
    if "credit balance" in lower or "insufficient_quota" in lower or "exceeded your current quota" in lower:
        where = " at console.anthropic.com" if ai["kind"] == "anthropic" else ""
        return _unmade(f"This API key is out of credit: add some{where}")
    if status in (401, 403) or "api key not valid" in lower:
        return _unmade(f"{who} refused the API key: connect it again in Settings → AI")
    if status == 429:
        return _unmade(f"{who} is busy or over its limit: try again in a minute")
    if status == 404:
        return _unmade(f"{who} doesn't have the model {ai['model']}: pick another in Settings → AI")
    return _unmade(f"{who} didn't answer ({status}): {said}")


def _read(ai: dict[str, Any], response: Any, grew: Callable[[str], None], deadline: float) -> str:
    """The answer a stream writes, each piece passed on as it comes. A stream cut off, stopped or past the
    deadline fails in plain words."""
    who, kind, written = name(ai), ai["kind"], ""
    for event in _events(response):
        if time.monotonic() > deadline:
            raise _unmade(f"{who} took more than {round(_timeout() / 60)} minutes")
        piece, stop = "", None
        if isinstance(event.get("error"), dict) or event.get("type") == "error":
            error = cast(dict[str, Any], event.get("error") or {})
            raise _unmade(f"{who} stopped answering: {hidden(str(error.get('message') or error))[:300]}")
        if kind == "anthropic":
            delta = cast(dict[str, Any], event.get("delta") or {})
            # The answer is the text block; the thinking before it is passed over.
            if event.get("type") == "content_block_start":
                written = ""
            elif delta.get("type") == "text_delta":
                piece = str(delta.get("text") or "")
            if delta.get("stop_reason") == "max_tokens":
                stop = "length"
            if event.get("type") == "message_delta" and event.get("usage"):
                log.info("%s's usage: %s", who, json.dumps(event["usage"]))
        elif kind == "openai":
            for choice in cast(list[Any], event.get("choices") or []):
                c = cast(dict[str, Any], choice)
                piece += str(cast(dict[str, Any], c.get("delta") or {}).get("content") or "")
                if c.get("finish_reason") == "length":
                    stop = "length"
        else:
            for candidate in cast(list[Any], event.get("candidates") or []):
                c = cast(dict[str, Any], candidate)
                for part in cast(list[Any], cast(dict[str, Any], c.get("content") or {}).get("parts") or []):
                    p = cast(dict[str, Any], part)
                    if not p.get("thought"):  # Its thinking isn't its answer.
                        piece += str(p.get("text") or "")
                reason = c.get("finishReason")
                if reason == "MAX_TOKENS":
                    stop = "length"
                elif reason not in (None, "STOP", "FINISH_REASON_UNSPECIFIED"):
                    raise _unmade(f"{who} stopped answering: {reason}")
            if event.get("usageMetadata"):
                log.info("%s's usage: %s", who, json.dumps(event["usageMetadata"]))
        if piece:
            written += piece
            grew(written)
        if stop == "length":
            raise _unmade(f"{who}'s answer was cut off before it finished")
    return written


def _answer(written: str, schema: dict[str, Any]) -> dict[str, Any]:
    """The answer written, as the JSON object the schema asks for, or the model couldn't follow it."""
    text = written.strip()
    try:
        answer: Any = json.loads(text)
    except ValueError:
        try:  # Some write it in a code block, or say something around it.
            answer = json.loads(text[text.index("{") : text.rindex("}") + 1])
        except ValueError:
            raise _unmade(UNFOLLOWED) from None
    if not isinstance(answer, dict):
        raise _unmade(UNFOLLOWED)
    found = cast(dict[str, Any], answer)
    try:
        jsonschema.validate(found, schema)
    except jsonschema.ValidationError:
        raise _unmade(UNFOLLOWED) from None
    return found


def _timeout() -> float:
    from jobbot_engine.resume.make import CLAUDE_TIMEOUT

    return float(CLAUDE_TIMEOUT)


def ask_api(
    ai: dict[str, Any],
    system: str,
    prompt: str,
    schema: dict[str, Any],
    hear: Callable[[str], None] | None,
    watch: Callable[[str], None] | None,
) -> dict[str, Any]:
    """One call to the provider of an API key, read as it streams: the reply heard and the answer watched as
    they're written. The answer fits `schema`, or the call fails in plain words."""
    from jobbot_engine.resume.make import growing

    if not ai.get("model"):
        raise _unmade("Pick a model in Settings → AI")
    who = name(ai)
    plain = False
    while True:
        url, headers, body = _request(ai, system, prompt, schema, plain)
        try:
            timeout = (15, _timeout())
            response: Any = requests.post(url, headers=headers, json=body, stream=True, timeout=timeout)
        except requests.RequestException as error:
            raise _unmade(f"{who} couldn't be reached: {hidden(str(error))[:200]}") from None
        try:
            if response.status_code != 200:
                said = _said(response)
                # A provider that can't be given a schema is asked again for plain JSON, once.
                if ai["kind"] == "openai" and not plain and response.status_code == 400 and _no_schema(said):
                    plain = True
                    continue
                raise _refused(ai, response.status_code, said)
            written = _read(ai, response, growing(hear, watch), time.monotonic() + _timeout())
        except requests.RequestException as error:
            raise _unmade(f"{who} stopped answering: {hidden(str(error))[:200]}") from None
        finally:
            response.close()
        return _answer(written, schema)


def _no_schema(said: str) -> bool:
    """Whether a provider refused a call because it can't be given a JSON Schema."""
    lower = said.lower()
    return "response_format" in lower or "json_schema" in lower
