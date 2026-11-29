"""Create benchmark users and API keys, and give them a very large quota.

New keys allow only 10 requests per minute, which would turn a load test into a
test of the rate limiter. This script registers throw-away users through the
real API, then raises their quota directly in the database (there is
deliberately no API for that).

Run it from the backend folder so it can read the same settings as the app:

    cd backend
    python ../benchmarks/prepare_keys.py            # create keys
    python ../benchmarks/prepare_keys.py --cleanup  # delete them afterwards

It writes benchmarks/keys.txt (high quota, one key per line) and
benchmarks/limited_key.txt (default quota of 10, for the rate-limit scenario).
"""

import argparse
import json
import secrets
import sys
import urllib.error
import urllib.request
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path.cwd()))
from app.config import settings  # noqa: E402  (needs backend/ on the path)

HERE = Path(__file__).resolve().parent
PASSWORD = "Bench-" + secrets.token_hex(8)
PREFIX = "bench-"


def post(base, path, body=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else b""
    request = urllib.request.Request(base + path, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        sys.exit(f"{path} failed with HTTP {error.code}: {error.read().decode()[:200]}")
    except urllib.error.URLError as error:
        sys.exit(f"Cannot reach the gateway at {base}: {error.reason}")


def make_key(base, username):
    post(base, "/api/v1/auth/register", {"username": username, "password": PASSWORD})
    token = post(base, "/api/v1/auth/login", {"username": username, "password": PASSWORD})[
        "access_token"
    ]
    return post(base, "/api/v1/keys/generate", token=token)["api_key"]


def sync_dsn():
    # The app uses the async driver name; psycopg wants a plain postgresql:// URL.
    return settings.database_url.replace("postgresql+psycopg://", "postgresql://")


def cleanup():
    with psycopg.connect(sync_dsn()) as conn:
        conn.execute(
            "DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users WHERE username LIKE %s)",
            (PREFIX + "%",),
        )
        deleted = conn.execute("DELETE FROM users WHERE username LIKE %s", (PREFIX + "%",)).rowcount
    for name in ("keys.txt", "limited_key.txt"):
        (HERE / name).unlink(missing_ok=True)
    print(f"Deleted {deleted} benchmark users and their keys.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gateway", default="http://127.0.0.1:8000")
    parser.add_argument("--keys", type=int, default=20, help="number of high-quota keys")
    parser.add_argument("--quota", type=int, default=1_000_000)
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()

    if args.cleanup:
        return cleanup()

    run = secrets.token_hex(3)
    fast = [make_key(args.gateway, f"{PREFIX}{run}-{i}") for i in range(args.keys)]
    limited = make_key(args.gateway, f"{PREFIX}{run}-limited")

    with psycopg.connect(sync_dsn()) as conn:
        # The limited user is named ...-limited and keeps the default quota.
        updated = conn.execute(
            "UPDATE api_keys SET quota_limit = %s WHERE user_id IN "
            "(SELECT id FROM users WHERE username LIKE %s AND username NOT LIKE %s)",
            (args.quota, f"{PREFIX}{run}-%", "%-limited"),
        ).rowcount
    if updated != len(fast):
        sys.exit(f"Expected to raise {len(fast)} quotas but changed {updated}.")

    (HERE / "keys.txt").write_text("\n".join(fast) + "\n")
    (HERE / "limited_key.txt").write_text(limited + "\n")
    print(f"Wrote {len(fast)} keys (quota {args.quota}) and 1 limited key (quota 10).")


if __name__ == "__main__":
    main()
