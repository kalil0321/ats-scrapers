"""Adaptive Concurrency Controller for ats-scrapers.

Manages per-source bounded concurrency caps and adaptive rate-limiting (429 / timeout throttling).
Prevents single-provider rate-limits from affecting unrelated ATS platforms.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import ClassVar

log = logging.getLogger(__name__)

# Initial operating concurrency caps per ATS source
DEFAULT_CONCURRENCY_CAPS: dict[str, int] = {
    "greenhouse": 300,
    "lever": 300,
    "ashby": 300,
    "teamtailor": 300,
    "recruitee": 30,
    "bamboohr": 300,
    "workable": 300,
    "smartrecruiters": 300,
    "personio": 300,
    "workday": 300,
    "jazzhr": 300,
    "avature": 300,
    "eightfold": 300,
    "join_com": 300,
    "darwinbox": 300,
    "gem": 300,
    "rippling": 300,
    "breezy": 300,
    "pinpoint": 300,
    "adp": 300,
    "dayforce": 300,
    "cornerstone": 300,
    "paylocity": 300,
    "ukg": 300,
    "taleo": 300,
    "successfactors": 300,
    "gupy": 300,
    "icims": 300,
    "jobvite": 300,
    "moka": 300,
    "oracle": 300,
    "pageup": 300,
    "phenom": 300,
    "recruiterbox": 300,
    "meta": 50,
    "tesla": 50,
}

DEFAULT_CAP = 300
MIN_CAP = 1


class AdaptiveSemaphore:
    """Semaphore wrapper that dynamically adjusts concurrency bound upon 429 / timeout signals."""

    def __init__(self, name: str, max_cap: int) -> None:
        self.name = name
        self.max_cap = max_cap
        self.current_cap = max_cap
        self._semaphore = asyncio.Semaphore(max_cap)
        self.consecutive_successes = 0
        self.total_429s = 0
        self.total_timeouts = 0
        self.last_throttled_at: float = 0.0
        self.active_tasks: int = 0
        self.max_active_tasks: int = 0

    async def acquire(self) -> None:
        await self._semaphore.acquire()
        self.active_tasks += 1
        if self.active_tasks > self.max_active_tasks:
            self.max_active_tasks = self.active_tasks

    def release(self) -> None:
        self.active_tasks = max(0, self.active_tasks - 1)
        self._semaphore.release()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.release()

    def report_429(self, retry_after: float | None = None) -> None:
        """Throttle concurrency down upon receiving a 429 response."""
        self.total_429s += 1
        self.consecutive_successes = 0
        now = time.monotonic()
        if now - self.last_throttled_at < 2.0:
            return  # avoid multi-thread throttle cascading
        self.last_throttled_at = now

        old_cap = self.current_cap
        new_cap = max(MIN_CAP, old_cap // 2)
        if new_cap != old_cap:
            log.warning(
                "Source '%s' received 429 — reducing concurrency cap from %d to %d",
                self.name, old_cap, new_cap
            )
            self.current_cap = new_cap

    def report_timeout(self) -> None:
        """Slightly reduce concurrency on repeated timeouts."""
        self.total_timeouts += 1
        self.consecutive_successes = 0
        now = time.monotonic()
        if now - self.last_throttled_at < 5.0:
            return
        self.last_throttled_at = now

        old_cap = self.current_cap
        new_cap = max(MIN_CAP, int(old_cap * 0.75))
        if new_cap != old_cap:
            log.warning(
                "Source '%s' experienced timeout — reducing cap from %d to %d",
                self.name, old_cap, new_cap
            )
            self.current_cap = new_cap

    def report_success(self) -> None:
        """Gradually recover concurrency after sustained successful requests."""
        self.consecutive_successes += 1
        if self.consecutive_successes >= 20 and self.current_cap < self.max_cap:
            old_cap = self.current_cap
            self.current_cap = min(self.max_cap, old_cap + 1)
            self.consecutive_successes = 0
            log.debug(
                "Source '%s' healthy — increasing concurrency cap from %d to %d",
                self.name, old_cap, self.current_cap
            )


class AdaptiveConcurrencyController:
    """Global manager for per-source adaptive semaphores."""

    _instances: ClassVar[dict[str, AdaptiveSemaphore]] = {}
    _lock: ClassVar[asyncio.Lock | None] = None

    @classmethod
    def get_semaphore(cls, source_name: str) -> AdaptiveSemaphore:
        source_key = source_name.lower().strip()
        if source_key not in cls._instances:
            cap = DEFAULT_CONCURRENCY_CAPS.get(source_key, DEFAULT_CAP)
            cls._instances[source_key] = AdaptiveSemaphore(source_key, cap)
        return cls._instances[source_key]

    @classmethod
    def reset(cls) -> None:
        cls._instances.clear()
