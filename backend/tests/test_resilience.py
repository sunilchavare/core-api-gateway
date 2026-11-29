import asyncio
from unittest.mock import patch

import httpx
import pytest
from prometheus_client import REGISTRY
from pydantic import ValidationError

import app.resilience as resilience
from app.config import Settings
from app.resilience import CircuitBreaker, backoff_delay, send_with_retries
from app.routes import Service

API_KEY = {"X-API-Key": "unused"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def sample(name, labels=None):
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


# --- Circuit breaker state machine -------------------------------------------


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def breaker(clock):
    return CircuitBreaker("unit", failure_threshold=3, recovery_seconds=30, clock=clock)


def fail(breaker, times):
    for _ in range(times):
        assert breaker.allow()
        breaker.record_failure()


def test_a_new_breaker_is_closed_and_allows_requests(breaker):
    assert breaker.state == "closed"
    assert breaker.allow() is True


def test_it_opens_after_the_threshold_of_consecutive_failures(breaker):
    fail(breaker, 2)
    assert breaker.state == "closed"

    fail(breaker, 1)

    assert breaker.state == "open"
    assert breaker.allow() is False


def test_a_success_resets_the_failure_count(breaker):
    fail(breaker, 2)
    breaker.record_success()
    fail(breaker, 2)

    assert breaker.state == "closed"


def test_it_stays_open_until_the_recovery_time_has_passed(breaker, clock):
    fail(breaker, 3)

    clock.advance(29)
    assert breaker.allow() is False

    clock.advance(1)
    assert breaker.allow() is True
    assert breaker.state == "half_open"


def test_only_one_trial_request_is_allowed_while_half_open(breaker, clock):
    fail(breaker, 3)
    clock.advance(30)

    assert breaker.allow() is True
    assert breaker.allow() is False
    assert breaker.allow() is False


def test_a_successful_trial_closes_the_breaker(breaker, clock):
    fail(breaker, 3)
    clock.advance(30)
    breaker.allow()

    breaker.record_success()

    assert breaker.state == "closed"
    assert breaker.allow() is True
    # The old failures are forgotten: it takes a full threshold to open again.
    fail(breaker, 2)
    assert breaker.state == "closed"


def test_a_failed_trial_reopens_with_a_fresh_timer(breaker, clock):
    fail(breaker, 3)
    clock.advance(30)
    breaker.allow()

    breaker.record_failure()

    assert breaker.state == "open"
    clock.advance(29)
    assert breaker.allow() is False
    clock.advance(1)
    assert breaker.allow() is True


def test_releasing_an_unfinished_trial_lets_another_one_through(breaker, clock):
    # A trial that was cancelled before it finished must not block the service forever.
    fail(breaker, 3)
    clock.advance(30)
    breaker.allow()

    breaker.release()

    assert breaker.allow() is True


def test_release_does_nothing_when_closed(breaker):
    breaker.release()

    assert breaker.state == "closed"
    assert breaker.allow() is True


def test_retry_after_counts_down_and_is_at_least_one_second(breaker, clock):
    fail(breaker, 3)
    assert breaker.retry_after() == 30

    clock.advance(10.2)
    assert breaker.retry_after() == 20

    clock.advance(19.7)
    assert breaker.retry_after() == 1


def test_the_state_is_exported_as_a_metric(clock):
    breaker = CircuitBreaker("gauge-test", 1, 30, clock=clock)
    labels = {"service": "gauge-test"}

    assert sample("gateway_circuit_state", labels) == 0  # closed

    breaker.allow()
    breaker.record_failure()
    assert sample("gateway_circuit_state", labels) == 2  # open

    clock.advance(30)
    breaker.allow()
    assert sample("gateway_circuit_state", labels) == 1  # half open

    breaker.record_success()
    assert sample("gateway_circuit_state", labels) == 0


def test_each_service_gets_its_own_breaker():
    a = resilience.get_breaker("one")
    b = resilience.get_breaker("two")

    assert a is not b
    assert resilience.get_breaker("one") is a


# --- Retry helper -------------------------------------------------------------


def run(coro):
    return asyncio.run(coro)


def sender(*outcomes):
    """A send() that returns or raises the given outcomes in order, and counts calls."""
    calls = []

    async def send():
        calls.append(1)
        outcome = outcomes[min(len(calls), len(outcomes)) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome)

    send.calls = calls
    return send


def retrying(send, method="GET", attempts=3, budget=10.0, backoff=0.1):
    return run(
        send_with_retries(
            send,
            method=method,
            service="retry-test",
            max_attempts=attempts,
            budget_seconds=budget,
            backoff_seconds=backoff,
        )
    )


def test_a_get_is_retried_after_a_connection_error_until_it_succeeds():
    send = sender(httpx.ConnectError("x"), httpx.ConnectError("x"), 200)

    assert retrying(send).status_code == 200
    assert len(send.calls) == 3


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_get_is_retried_after_a_gateway_status(status):
    send = sender(status, 200)

    assert retrying(send).status_code == 200
    assert len(send.calls) == 2


def test_the_attempts_are_limited_and_the_last_response_is_returned():
    send = sender(503)

    assert retrying(send, attempts=3).status_code == 503
    assert len(send.calls) == 3


def test_the_last_error_is_raised_when_every_attempt_fails():
    send = sender(httpx.ConnectError("down"))

    with pytest.raises(httpx.ConnectError):
        retrying(send, attempts=3)
    assert len(send.calls) == 3


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_unsafe_methods_are_never_retried(method):
    # A POST that timed out may already have been processed; sending it again
    # could create a second order or a second payment.
    send = sender(503, 200)

    assert retrying(send, method=method).status_code == 503
    assert len(send.calls) == 1


def test_unsafe_methods_are_not_retried_after_connection_errors_either():
    send = sender(httpx.ConnectError("x"), 200)

    with pytest.raises(httpx.ConnectError):
        retrying(send, method="POST")
    assert len(send.calls) == 1


@pytest.mark.parametrize("status", [200, 404, 429, 500])
def test_other_statuses_are_not_retried(status):
    # A 500 means the service is running but broken: repeating the call rarely helps.
    send = sender(status, 200)

    assert retrying(send).status_code == status
    assert len(send.calls) == 1


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.ReadError("reset")])
def test_errors_after_the_request_was_sent_are_not_retried(error):
    send = sender(error, 200)

    with pytest.raises(type(error)):
        retrying(send)
    assert len(send.calls) == 1


def test_retrying_stops_when_the_time_budget_is_used_up():
    send = sender(503)
    # The first backoff (0.5-1.0 s) already exceeds a 0.2 s budget.
    assert retrying(send, attempts=5, budget=0.2, backoff=1.0).status_code == 503
    assert len(send.calls) == 1


def test_it_waits_with_exponential_backoff_between_attempts(monkeypatch):
    waits = []

    async def record(seconds):
        waits.append(seconds)

    monkeypatch.setattr(resilience, "backoff_sleep", record)

    retrying(sender(503), attempts=3, backoff=0.1)

    assert len(waits) == 2
    assert 0.05 <= waits[0] <= 0.1
    assert 0.1 <= waits[1] <= 0.2


def test_backoff_delay_grows_and_has_jitter():
    first = {backoff_delay(1, 0.1) for _ in range(50)}
    assert len(first) > 1  # jittered
    assert all(0.05 <= d <= 0.1 for d in first)
    assert all(0.4 <= backoff_delay(4, 0.1) <= 0.8 for _ in range(50))


def test_every_retry_is_counted():
    before = sample("gateway_upstream_retries_total", {"service": "retry-test"})

    retrying(sender(503, 503, 200))

    assert sample("gateway_upstream_retries_total", {"service": "retry-test"}) == before + 2


# --- Through the proxy ----------------------------------------------------------


@pytest.fixture
def flaky(mocked_client, fake_downstream):
    """Make the downstream return the given statuses in order and count the calls."""

    def setup(*statuses):
        calls = []

        def handler(request):
            calls.append(request.method)
            status = statuses[min(len(calls), len(statuses)) - 1]
            if isinstance(status, Exception):
                raise status
            return httpx.Response(status, json={"n": len(calls)})

        fake_downstream(handler)
        return calls

    return setup


def test_a_get_survives_a_temporary_downstream_failure(mocked_client, flaky):
    calls = flaky(503, 503, 200)

    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 200
    assert len(calls) == 3


def test_a_post_is_sent_once_and_the_failure_is_passed_through(mocked_client, flaky):
    calls = flaky(503, 200)

    response = mocked_client.post("/api/v1/proxy/hello/x", headers=API_KEY, json={})

    assert response.status_code == 503
    assert len(calls) == 1


def test_a_get_to_a_dead_service_is_attempted_three_times_then_fails_with_502(
    mocked_client, flaky
):
    calls = flaky(httpx.ConnectError("refused"))

    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 502
    assert response.json()["detail"] == "Downstream service unavailable"
    assert len(calls) == 3


def test_retries_do_not_change_what_is_counted_as_one_upstream_request(
    mocked_client, flaky
):
    labels = {"service": "hello", "outcome": "success"}
    before = sample("gateway_upstream_requests_total", labels)
    flaky(503, 200)

    mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert sample("gateway_upstream_requests_total", labels) == before + 1


def fail_requests(client, count, method="get"):
    return [
        getattr(client, method)("/api/v1/proxy/hello/x", headers=API_KEY) for _ in range(count)
    ]


def test_the_breaker_opens_after_repeated_failures_and_stops_calling_the_service(
    mocked_client, flaky
):
    calls = flaky(httpx.ConnectError("refused"))
    threshold = resilience.get_breaker("hello").failure_threshold

    fail_requests(mocked_client, threshold)
    calls_before = len(calls)
    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 503
    assert response.json()["detail"] == "Service temporarily unavailable"
    assert int(response.headers["Retry-After"]) >= 1
    assert len(calls) == calls_before  # the downstream was not contacted


def test_retries_inside_one_request_count_as_a_single_failure(mocked_client, flaky):
    # Three attempts per GET must not trip a threshold of five after two requests.
    flaky(httpx.ConnectError("refused"))
    threshold = resilience.get_breaker("hello").failure_threshold

    fail_requests(mocked_client, threshold - 1)

    assert resilience.get_breaker("hello").state == "closed"


def test_an_open_breaker_rejects_every_method_without_calling_the_service(
    mocked_client, flaky
):
    calls = flaky(httpx.ConnectError("refused"))
    fail_requests(mocked_client, resilience.get_breaker("hello").failure_threshold)
    calls_before = len(calls)

    for method in ("post", "put", "patch", "delete"):
        assert getattr(mocked_client, method)(
            "/api/v1/proxy/hello/x", headers=API_KEY
        ).status_code == 503

    assert len(calls) == calls_before


def test_an_open_breaker_does_not_affect_other_services(mocked_client, fake_downstream):
    def handler(request):
        if request.url.host == "broken.test":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={})

    fake_downstream(handler)
    services = {
        "broken": Service("broken", "http://broken.test", 10.0),
        "healthy": Service("healthy", "http://healthy.test", 10.0),
    }
    with patch.dict("main.SERVICES", services, clear=True):
        for _ in range(resilience.get_breaker("broken").failure_threshold):
            mocked_client.get("/api/v1/proxy/broken/x", headers=API_KEY)

        assert mocked_client.get("/api/v1/proxy/broken/x", headers=API_KEY).status_code == 503
        assert mocked_client.get("/api/v1/proxy/healthy/x", headers=API_KEY).status_code == 200


def test_the_service_is_tried_again_after_the_recovery_time(mocked_client, flaky, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(resilience, "now", clock)
    calls = flaky(httpx.ConnectError("refused"))
    breaker = resilience.get_breaker("hello")
    fail_requests(mocked_client, breaker.failure_threshold)
    assert breaker.state == "open"

    clock.advance(breaker.recovery_seconds)
    calls.clear()
    flaky(200)  # the service has recovered
    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 200
    assert breaker.state == "closed"


def test_a_failed_trial_request_opens_the_breaker_again(mocked_client, flaky, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(resilience, "now", clock)
    flaky(httpx.ConnectError("refused"))
    breaker = resilience.get_breaker("hello")
    fail_requests(mocked_client, breaker.failure_threshold)

    clock.advance(breaker.recovery_seconds)
    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 502  # the trial went through and failed
    assert breaker.state == "open"
    assert mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY).status_code == 503


def test_downstream_client_errors_and_500s_do_not_open_the_breaker(mocked_client, flaky):
    for status in (404, 500):
        flaky(status)
        fail_requests(mocked_client, resilience.get_breaker("hello").failure_threshold + 2)

        assert resilience.get_breaker("hello").state == "closed"


def test_gateway_statuses_from_the_service_open_the_breaker(mocked_client, flaky):
    flaky(503)

    fail_requests(mocked_client, resilience.get_breaker("hello").failure_threshold)

    assert resilience.get_breaker("hello").state == "open"


def test_a_downstream_timeout_counts_as_a_failure_but_is_not_retried(mocked_client, flaky):
    calls = flaky(httpx.ReadTimeout("slow"))

    response = mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert response.status_code == 504
    assert len(calls) == 1
    assert resilience.get_breaker("hello")._failures == 1


def test_rejections_are_counted_and_logged(mocked_client, flaky, caplog):
    flaky(httpx.ConnectError("refused"))
    fail_requests(mocked_client, resilience.get_breaker("hello").failure_threshold)
    labels = {"service": "hello"}
    before = sample("gateway_circuit_rejections_total", labels)

    with caplog.at_level("WARNING"):
        mocked_client.get("/api/v1/proxy/hello/x", headers=API_KEY)

    assert sample("gateway_circuit_rejections_total", labels) == before + 1
    assert sample("gateway_circuit_state", labels) == 2
    assert any("Circuit open" in record.getMessage() for record in caplog.records)


def test_unknown_services_do_not_create_breakers(mocked_client, flaky):
    flaky(200)

    mocked_client.get("/api/v1/proxy/not-registered/x", headers=API_KEY)

    assert "not-registered" not in resilience.BREAKERS


# --- Configuration ------------------------------------------------------------


@pytest.fixture
def make_settings(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "x")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@h/db")

    def make(**env):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return Settings(_env_file=None)

    return make


def test_resilience_settings_have_sensible_defaults(make_settings):
    settings = make_settings()

    assert settings.circuit_failure_threshold == 5
    assert settings.circuit_recovery_seconds == 30
    assert settings.retry_max_attempts == 3
    assert settings.retry_backoff_seconds == 0.1


@pytest.mark.parametrize(
    "name, value",
    [
        ("CIRCUIT_FAILURE_THRESHOLD", "0"),
        ("CIRCUIT_RECOVERY_SECONDS", "0"),
        ("RETRY_MAX_ATTEMPTS", "0"),
        ("RETRY_MAX_ATTEMPTS", "6"),
        ("RETRY_BACKOFF_SECONDS", "-1"),
    ],
)
def test_invalid_resilience_settings_are_rejected(make_settings, name, value):
    with pytest.raises(ValidationError):
        make_settings(**{name: value})


def test_retries_can_be_turned_off(make_settings):
    assert make_settings(RETRY_MAX_ATTEMPTS="1").retry_max_attempts == 1
