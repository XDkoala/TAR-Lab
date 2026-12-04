"""One Chat Completions call, with retries on rate limits and server errors.

The key only ever goes into the ``Authorization`` header; error texts are scrubbed of it
before they can reach a log or the ledger.
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from typing import Any

import httpx2

from tar_lab.core.workorder import Usage

from .config import Profile

RETRY_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504})
BACKOFF_SECONDS = (2.0, 8.0, 30.0)  # override: TARLAB_API_BACKOFF="2,8,30" ("" = no retry)
MAX_RETRY_AFTER = 60.0


class ApiError(RuntimeError):
    """A failed call. Rate limits say "rate limit (HTTP 429)" so the kernel treats them as an
    exhausted quota (``process.quota_error``)."""


def post(profile: Profile, path: str, body: dict[str, Any], *,
         timeout: float | None = None, sleep: Any = time.sleep) -> dict[str, Any]:
    """POST ``body`` to ``<base_url>/<path>`` and return the JSON reply, retrying rate limits,
    server errors and dropped connections."""
    key = profile.api_key()
    url = f"{profile.base_url}/{path}"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    limit = min(timeout or profile.request_timeout, profile.request_timeout)
    last = ""
    backoff = _backoff()
    for attempt in range(len(backoff) + 1):
        try:
            response = httpx2.post(url, json=body, headers=headers,
                                   timeout=httpx2.Timeout(limit, connect=30.0))
        except httpx2.TransportError as exc:
            last = f"{type(exc).__name__}: {exc}"
            if attempt == len(backoff):
                break
            sleep(backoff[attempt])
            continue
        if response.status_code == 200:
            data = response.json()
            if not isinstance(data, dict):
                raise ApiError(_scrub(f"malformed response: {str(data)[:500]}", key))
            return data
        last = f"HTTP {response.status_code}: {response.text[:500]}"
        if response.status_code not in RETRY_STATUSES or attempt == len(backoff):
            break
        sleep(min(_retry_after(response) or backoff[attempt], MAX_RETRY_AFTER))
    if last.startswith("HTTP 429"):
        last = f"rate limit ({last})"
    raise ApiError(_scrub(f"{profile.executor} ({profile.model}): {last}", key))


def chat(profile: Profile, messages: Sequence[dict[str, Any]], *,
         tools: Sequence[dict[str, Any]] | None = None,
         response_format: dict[str, Any] | None = None,
         timeout: float | None = None,
         sleep: Any = time.sleep) -> tuple[dict[str, Any], Usage]:
    """The assistant message of one Chat Completions call, and its token usage."""
    body: dict[str, Any] = {"model": profile.model, "messages": list(messages),
                            **profile.extra_body}
    if tools:
        body["tools"] = list(tools)
    if response_format:
        body["response_format"] = response_format
    if profile.max_output_tokens:
        body["max_tokens"] = profile.max_output_tokens
    data = post(profile, "chat/completions", body, timeout=timeout, sleep=sleep)
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ApiError(f"malformed response: {str(data)[:500]}") from exc
    return message, usage_of(data.get("usage") or {})


def usage_of(u: dict[str, Any]) -> Usage:
    """Chat Completions (``prompt_tokens``; cached in OpenAI's ``prompt_tokens_details`` or
    DeepSeek's ``prompt_cache_hit_tokens``) or Responses (``input_tokens``)."""
    if "input_tokens" in u:
        return Usage(int(u.get("input_tokens", 0)),
                     int((u.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0),
                     int(u.get("output_tokens", 0)))
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens", 0)
    return Usage(int(u.get("prompt_tokens", 0)), int(cached or 0),
                 int(u.get("completion_tokens", 0)))


def _backoff() -> tuple[float, ...]:
    raw = os.environ.get("TARLAB_API_BACKOFF")
    if raw is None:
        return BACKOFF_SECONDS
    return tuple(float(x) for x in raw.split(",") if x.strip())


def _retry_after(response: httpx2.Response) -> float | None:
    try:
        return float(response.headers.get("retry-after", ""))
    except ValueError:
        return None


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "***") if key else text
