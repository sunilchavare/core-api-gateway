"""Load-test scenarios for the gateway. Pick one by class name:

    locust -f benchmarks/locustfile.py --headless -u 32 -r 32 -t 40s --reset-stats \
        --host http://127.0.0.1:8000 GatewayUser

DirectUser  calls the demo downstream service itself: the baseline.
GatewayUser calls the same endpoint through the gateway (key check, rate limit,
            proxy). The difference from DirectUser is the cost of the gateway.
RejectedUser keeps sending requests with a key that is over its quota, so every
            request is answered with 429. This is the cheapest request the
            gateway can serve that still touches Redis.

Run `python ../benchmarks/prepare_keys.py` from backend/ first.
"""

import os
import random
from pathlib import Path

from locust import HttpUser, constant, task

HERE = Path(__file__).resolve().parent
DOWNSTREAM = os.environ.get("DOWNSTREAM_URL", "http://127.0.0.1:8001")


def read_keys(name):
    path = HERE / name
    if not path.exists():
        raise SystemExit(f"{path} is missing. Run prepare_keys.py first (see its docstring).")
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


class DirectUser(HttpUser):
    """Baseline: the downstream service without the gateway."""

    wait_time = constant(0)

    @task
    def hello(self):
        self.client.get(f"{DOWNSTREAM}/hello", name="direct /hello")


class GatewayUser(HttpUser):
    """The same endpoint through the gateway, spread over many API keys."""

    wait_time = constant(0)

    def on_start(self):
        self.keys = read_keys("keys.txt")

    @task
    def hello(self):
        self.client.get(
            "/api/v1/proxy/hello/hello",
            headers={"X-API-Key": random.choice(self.keys)},
            name="gateway /proxy/hello/hello",
        )


class RejectedUser(HttpUser):
    """One key far over its quota: every response should be 429."""

    wait_time = constant(0)

    def on_start(self):
        self.key = read_keys("limited_key.txt")[0]

    @task
    def hello(self):
        with self.client.get(
            "/api/v1/proxy/hello/hello",
            headers={"X-API-Key": self.key},
            name="gateway rejected (429)",
            catch_response=True,
        ) as response:
            # 429 is the expected answer here. The first 10 requests get through.
            if response.status_code in (200, 429):
                response.success()
            else:
                response.failure(f"unexpected status {response.status_code}")
