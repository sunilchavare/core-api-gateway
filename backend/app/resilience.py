"""Circuit breakers and retries for calls to downstream services.

Both state live in this process's memory (like the metrics), so with several
gateway instances each one decides for itself.
"""

import asyncio
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable

import httpx

from app.config import settings
from app.metrics import CIRCUIT_STATE, UPSTREAM_RETRIES

logger = logging.getLogger("gateway.resilience")

# Only methods that are safe to repeat. A POST that timed out may already have
# been processed, so sending it again could do the work twice.
RETRYABLE_METHODS = frozenset({"GET"})

# The service (or something in front of it) says it cannot answer right now.
# Plain 500 is not included: the service is up but broken, and repeating the
# call rarely helps.
FAILURE_STATUSES = frozenset({502, 503, 504})

# Errors where the request never reached the service, so repeating it is safe
# even though a read timeout or reset (request possibly processed) is not retried.
RETRYABLE_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout)

_STATE_VALUES = {"closed": 0, "half_open": 1, "open": 2}


def now() -> float:
    return time.monotonic()


class CircuitBreaker:
    """Stops calling a service that keeps failing, then tests it carefully.

    closed:    calls go through; consecutive failures are counted.
    open:      calls are rejected immediately, until `recovery_seconds` pass.
    half_open: exactly one trial call is allowed. Success closes the breaker,
               failure opens it again with a fresh timer.
    """

    def __init__(self, name, failure_threshold, recovery_seconds, clock=None):
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self._clock = clock
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._trial_in_flight = False
        self._publish()

    def _now(self) -> float:
        return self._clock() if self._clock else now()

    def _set(self, state: str) -> None:
        if state != self._state:
            logger.warning(
                "Circuit breaker %s -> %s",
                self._state,
                state,
                extra={"service": self.name, "circuit_state": state},
            )
        self._state = state
        self._publish()

    def _publish(self) -> None:
        CIRCUIT_STATE.labels(self.name).set(_STATE_VALUES[self._state])

    @property
    def state(self) -> str:
        return self._state

    def allow(self) -> bool:
        """True if a call may go ahead. In half-open state this claims the one trial."""
        if self._state == "closed":
            return True
        if self._state == "open":
            if self._now() - self._opened_at < self.recovery_seconds:
                return False
            self._set("half_open")
            self._trial_in_flight = True
            return True
        # half_open
        if self._trial_in_flight:
            return False
        self._trial_in_flight = True
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._trial_in_flight = False
        self._set("closed")

    def record_failure(self) -> None:
        self._trial_in_flight = False
        if self._state == "half_open":
            self._open()
            return
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._open()

    def release(self) -> None:
        """Give back an unfinished trial (for example a cancelled request)."""
        if self._state == "half_open":
            self._trial_in_flight = False

    def _open(self) -> None:
        self._opened_at = self._now()
        self._set("open")

    def retry_after(self) -> int:
        """Whole seconds until a trial call will be allowed (at least 1)."""
        remaining = self.recovery_seconds - (self._now() - self._opened_at)
        return max(math.ceil(remaining), 1)


BREAKERS: dict[str, CircuitBreaker] = {}


def get_breaker(name: str) -> CircuitBreaker:
    breaker = BREAKERS.get(name)
    if breaker is None:
        breaker = BREAKERS[name] = CircuitBreaker(
            name, settings.circuit_failure_threshold, settings.circuit_recovery_seconds
        )
    return breaker


def reset_breakers() -> None:
    BREAKERS.clear()


def backoff_delay(attempt: int, base_seconds: float) -> float:
    """Exponential backoff with jitter: base, 2x base, 4x base ... (50-100% of each).

    Jitter keeps many clients from retrying at the same instant.
    """
    return base_seconds * (2 ** (attempt - 1)) * random.uniform(0.5, 1.0)


async def backoff_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def send_with_retries(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    method: str,
    service: str,
    max_attempts: int,
    budget_seconds: float,
    backoff_seconds: float,
) -> httpx.Response:
    """Call send(), repeating it for safe methods when the service looks unavailable.

    Retries stop when attempts run out or when waiting again would exceed
    `budget_seconds` in total, so retrying never makes a request wait much
    longer than the service's own timeout. The last response is returned, or
    the last error raised, when nothing succeeds.
    """
    attempts = max_attempts if method.upper() in RETRYABLE_METHODS else 1
    started = time.monotonic()

    for attempt in range(1, attempts + 1):
        response = None
        error = None
        try:
            response = await send()
        except RETRYABLE_ERRORS as exc:
            error = exc

        retryable = error is not None or response.status_code in FAILURE_STATUSES
        delay = backoff_delay(attempt, backoff_seconds)
        out_of_time = (time.monotonic() - started) + delay >= budget_seconds

        if not retryable or attempt == attempts or out_of_time:
            if error is not None:
                raise error
            return response

        UPSTREAM_RETRIES.labels(service).inc()
        await backoff_sleep(delay)

    raise AssertionError("unreachable")  # pragma: no cover
