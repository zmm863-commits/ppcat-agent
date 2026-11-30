"""Retry as a wrapper, not as provider behaviour.

`provider.py` states the rule: one attempt per adapter, no retries inside it.
This is where retries live instead, and the placement matters. Put them inside
an adapter and the first cancellation fights them; put them here and the policy
is one object you can test, swap, or turn off.

Two rules that make it safe:

  1. Never retry after any text reached the user. A retried stream would
     duplicate what was already printed -- and the log already recorded it.
  2. Only retry failures that a second attempt could plausibly fix. A 401 will
     fail identically forever; a 429 or a 502 will not.
"""
# SPDX-License-Identifier: MIT

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from .provider import Chunk, Done, ProviderError, TextDelta

RETRYABLE_MARKERS = (
    # A stream that died mid-JSON is transient; the same request usually works.
    "unparseable arguments",
    "ended without finish_reason",
    # A stream that drops the function name mid-tool-call is a provider glitch,
    # not a bad request: nothing was executed, so a second attempt is safe.
    "without a function name",
    "429",
    "500",
    "502",
    "503",
    "504",
    "rate limit",
    "速率限制",
    "timed out",
    "cannot reach",
    "stream broke",
    "overloaded",
)


def is_retryable(error: Exception) -> bool:
    if not isinstance(error, ProviderError):
        return False
    message = str(error).lower()
    # Explicitly not retryable: the reply was cut by the output cap. Retrying
    # repeats the same too-large request and fails the same way.
    if message.startswith("truncated"):
        return False
    return any(marker.lower() in message for marker in RETRYABLE_MARKERS)


@dataclass
class RetryStats:
    attempts: int = 0
    retries: int = 0
    failures: list[str] = field(default_factory=list)


class RetryingProvider:
    """Wraps any provider with bounded, observable retries."""

    def __init__(
        self,
        inner: Any,
        attempts: int = 3,
        base_delay: float = 2.0,
        # Rate limits are not transient network blips: free tiers often ask you
        # to wait tens of seconds. A ceiling of 8s just burns every attempt in
        # the same window and fails anyway.
        max_delay: float = 45.0,
        sleep: Callable[[float], None] = time.sleep,
        on_retry: Callable[[int, float, str], None] | None = None,
    ):
        if attempts < 1:
            raise ValueError("attempts must be >= 1")
        self.inner = inner
        self.attempts = attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self._sleep = sleep
        self.on_retry = on_retry
        self.stats = RetryStats()

    @property
    def name(self) -> str:
        return f"{getattr(self.inner, 'name', 'provider')}+retry"

    def stream(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> Iterator[Chunk]:
        for attempt in range(1, self.attempts + 1):
            self.stats.attempts += 1
            emitted = False
            try:
                for chunk in self.inner.stream(messages, tools):
                    if isinstance(chunk, TextDelta) and chunk.text:
                        emitted = True
                    yield chunk
                return
            except ProviderError as exc:
                self.stats.failures.append(str(exc)[:200])
                last = attempt == self.attempts
                if emitted or last or not is_retryable(exc):
                    raise
                delay = min(self.max_delay, self.base_delay * (2 ** (attempt - 1)))
                # jitter: without it, parallel runs retry in lockstep and hit the
                # same window again
                delay *= 0.75 + (hash((attempt, len(self.stats.failures))) % 50) / 100.0
                self.stats.retries += 1
                if self.on_retry is not None:
                    self.on_retry(attempt, delay, str(exc)[:200])
                self._sleep(delay)
