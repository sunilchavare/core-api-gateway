# Core API Gateway

[![CI](https://github.com/sunilchavare/core-api-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/sunilchavare/core-api-gateway/actions/workflows/ci.yml)

An API gateway built with FastAPI, PostgreSQL, Redis, and HTTPX. Users register, create API keys, and send requests through the gateway to downstream services. The gateway checks each key, rate-limits it, and forwards the request.

> **Status:** a backend learning and portfolio project, tested locally with Docker Compose and in CI. It is not a production-hardened deployment. See [Known Limitations](#known-limitations) and the [changelog](CHANGELOG.md).

## Table of Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [How It Works](#how-it-works)
- [Quick Start](#quick-start)
- [Using the API](#using-the-api)
- [Configuration](#configuration)
- [Observability](#observability)
- [Benchmarks](#benchmarks)
- [Run the Frontend](#run-the-frontend)
- [Run Tests](#run-tests)
- [Endpoints](#endpoints)
- [Design Notes](#design-notes)
- [Troubleshooting](#troubleshooting)
- [Known Limitations](#known-limitations)
- [License](#license)

## Features

- Registration and login with short-lived JWT access tokens and revocable, rotating refresh tokens (bcrypt password hashing)
- API keys shown once and stored only as SHA-256 hashes; list and revoke your own keys; at most 5 active keys per user
- Proxying of GET, POST, PUT, PATCH, and DELETE requests to downstream services, with clear gateway errors (502, 503, 504)
- Per-service circuit breakers and automatic retries of safe (GET) requests, so one failing service answers fast instead of tying up the gateway
- Redis-backed sliding-window rate limiting per API key, with `Retry-After` on 429 responses
- Separate liveness (`/health`) and readiness (`/health/ready`) endpoints
- Structured JSON logs, a correlation ID on every request (forwarded to downstream services), and Prometheus metrics at `/metrics`
- PostgreSQL with SQLAlchemy 2.0 (async) and Alembic migrations
- Docker Compose environment: non-root containers, healthchecks, dropped capabilities
- Pytest suite (unit and integration) and a GitHub Actions pipeline that runs the backend tests and frontend lint and build
- React and Vite request-builder frontend for trying the gateway

## Screenshots

The bundled React frontend, running against a local gateway. API keys are masked by default.

| Account and keys | Request builder |
|---|---|
| ![Account and keys screen: signed in, a new API key shown once and masked](docs/images/account-and-keys.png) | ![Request builder after a request through the gateway returned HTTP 200](docs/images/request-builder.png) |

## How It Works

```mermaid
flowchart LR
    client(["Client or React UI"]) -- "HTTP + X-API-Key" --> obs

    subgraph gw ["Gateway (FastAPI, port 8000)"]
        direction TB
        obs["Correlation ID,<br/>JSON logs, metrics"] --> auth["API key check"]
        auth --> rl["Rate limit"]
        rl --> cb["Circuit breaker"]
        cb --> px["Proxy, with retries<br/>for GET"]
    end

    auth -- "key hash lookup" --> pg[("PostgreSQL<br/>users, keys, sessions")]
    rl -- "sliding window<br/>(Lua script)" --> rd[("Redis")]
    px -- "HTTPX" --> s1["hello service"]
    px -- "HTTPX" --> s2["other registered services"]
    prom(["Prometheus"]) -. "scrape /metrics" .-> obs
```

1. A user registers and logs in to receive a short-lived access token (JWT) and a refresh token.
2. The user uses the access token to generate an API key.
3. Clients send the key in the `X-API-Key` header on proxy requests.
4. For each proxy request the gateway validates the key, applies the rate limit, checks the service's circuit breaker, strips sensitive and hop-by-hop headers, and forwards the request to the registered downstream service over a shared connection pool.

What happens to one proxied request, including where each error response comes from:

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant P as PostgreSQL
    participant R as Redis
    participant S as Downstream service

    C->>G: GET /api/v1/proxy/{service}/{path} with X-API-Key
    G->>G: assign a correlation ID
    G->>P: look up the key by its SHA-256 hash
    alt unknown or revoked key
        G-->>C: 401
    end
    G->>R: sliding-window check (one atomic Lua script)
    alt over the quota
        G-->>C: 429 with Retry-After
    end
    G->>G: is the service registered and the path safe?
    alt unknown service or unsafe path
        G-->>C: 404 or 400
    end
    alt circuit breaker open
        G-->>C: 503 with Retry-After
    end
    G->>S: forward the request with X-Correlation-ID
    alt GET could not connect, or got 502, 503 or 504
        G->>S: retry with backoff, up to 3 attempts in total
    end
    S-->>G: response
    G-->>C: response with X-Correlation-ID
```

## Quick Start

### Prerequisites

Docker Engine and the Docker Compose plugin. You do not need to install PostgreSQL or Redis separately.

```bash
git clone https://github.com/sunilchavare/core-api-gateway.git
cd core-api-gateway
```

### 1. Configure environment

Copy the example file. `-n` means an existing `.env` is never overwritten:

```bash
cp -n .env.example .env
```

Edit `.env` and replace the placeholder values:

- **`POSTGRES_PASSWORD`**: letters, numbers, and underscores only. Compose inserts it into the database URL, so other characters can break the URL.
- **`SECRET_KEY`**: the secret used to sign JWTs. Generate one with:

  ```bash
  openssl rand -hex 32
  ```

> **Security:** keep `.env` private and never commit it. Use a unique `SECRET_KEY` for each environment.

### 2. Start services

```bash
docker compose up --build -d
```

This starts the gateway, PostgreSQL, Redis, and a demo downstream service. The gateway starts after the database, Redis, and downstream report healthy.

### 3. Apply database migrations

```bash
docker compose exec gateway alembic upgrade head
```

Run this again after pulling changes that add a migration.

### 4. Verify the gateway

```bash
curl http://localhost:8000/health
curl http://localhost:8000/health/ready
```

`/health` returns `{"status":"ok"}`. `/health/ready` also checks PostgreSQL and Redis and returns `503` if either is unavailable:

```json
{"status":"ok","database":"ok","redis":"ok"}
```

Interactive API documentation is at http://localhost:8000/docs.

### 5. Stop services

```bash
docker compose down
```

The PostgreSQL data volume is kept. Do not use `docker compose down -v` unless you intend to delete the stored data.

## Using the API

### 1. Register

Usernames are 3 to 50 characters (surrounding spaces are trimmed). Passwords are 8 to 72 bytes, which is the bcrypt limit.

```bash
curl -X POST http://localhost:8000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username": "demo_user", "password": "ChangeMe123!"}'
```

### 2. Log in

```bash
curl -X POST http://localhost:8000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username": "demo_user", "password": "ChangeMe123!"}'
```

The response contains an `access_token`, which expires after 30 minutes, and a `refresh_token`, which lasts 7 days (`REFRESH_TOKEN_DAYS`).

#### Staying logged in: refresh and logout

When the access token expires, exchange the refresh token for a new pair instead of logging in again:

```bash
curl -X POST http://localhost:8000/api/v1/auth/refresh \
  -H "Content-Type: application/json" \
  -d '{"refresh_token": "YOUR_REFRESH_TOKEN"}'
```

The response has a new `access_token` and a new `refresh_token`. **The refresh token you sent stops working**, so always store the new one. A wrong, expired or already-used token returns `401 Invalid refresh token`, with the same message for every reason.

If a refresh token that was already used is presented again, the gateway assumes a copy was stolen or the client is out of sync, and ends that whole login session: its newest token stops working too. Your other logins (another device, say) are not affected.

To log out, revoke the session:

```bash
curl -X POST http://localhost:8000/api/v1/auth/logout \
  -H "Content-Type: application/json" \
  -d '{"refresh_token": "YOUR_REFRESH_TOKEN"}'
```

This always returns `204`, even for an unknown token. Access tokens that were already issued keep working until they expire (at most 30 minutes), because they are stateless.

### 3. Generate an API key

```bash
curl -X POST http://localhost:8000/api/v1/keys/generate \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

Copy the `api_key` from the response. **It is shown only once**; the database stores only its hash. You can hold up to 5 active keys at a time (a 6th request returns `409`).

### 4. Manage your keys

List your keys (the secret is never returned):

```bash
curl http://localhost:8000/api/v1/keys \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

Revoke a key by its `id`. The key stops working immediately and frees a slot:

```bash
curl -X DELETE http://localhost:8000/api/v1/keys/KEY_ID \
  -H "Authorization: Bearer YOUR_ACCESS_TOKEN"
```

### 5. Call a downstream service through the gateway

```bash
curl http://localhost:8000/api/v1/proxy/hello/hello \
  -H "X-API-Key: YOUR_API_KEY"
```

Expected response:

```json
{"message":"Hello, world!"}
```

### Rate limiting

Each API key has a `quota_limit`. New keys allow **10 requests in any 60-second period**, measured as a sliding window: a request counts for 60 seconds after it is made, so there is no boundary where the quota suddenly resets. Extra requests receive `HTTP 429` with `{"detail": "Rate limit exceeded"}` and a `Retry-After` header giving the seconds until the oldest request leaves the window and a slot frees up. Blocked requests are not counted against the quota.

### Proxy routing

`/api/v1/proxy/{service}/{path}` forwards the request to the base URL registered for `{service}`, with `{path}` appended. Any number of services can be registered with the `DOWNSTREAM_SERVICES` setting, a JSON object of name to URL (or to an object with a URL and its own timeout):

```
DOWNSTREAM_SERVICES='{"hello": "http://downstream:8001", "billing": {"url": "http://billing:9000/api", "timeout": 5}}'
```

- Names are 1-32 lowercase letters, digits or hyphens and are case-sensitive.
- A URL must be `http://` or `https://` with a host and no credentials, query string or fragment. A path prefix such as `/api` is kept, so `/api/v1/proxy/billing/invoices/7` goes to `http://billing:9000/api/invoices/7`.
- `timeout` (seconds, up to 120) is optional and falls back to `DOWNSTREAM_TIMEOUT`.
- A bad value stops the gateway at startup with a clear error, instead of failing on the first request.
- The older `DOWNSTREAM_HELLO_URL` still registers a `hello` service, so existing `.env` files keep working. An explicit `hello` entry in `DOWNSTREAM_SERVICES` wins.
- Paths containing `.` or `..` segments (including encoded `%2e%2e`) are rejected with `400`, so a client cannot climb out of a service's URL prefix. Other special characters, such as an encoded `?` or `#`, stay part of the path.

#### Retries and circuit breaker

- **Retries:** only `GET` requests are retried, up to `RETRY_MAX_ATTEMPTS` attempts in total (default 3), with exponential backoff and jitter. A request is retried when the connection could not be made, or the service answered `502`, `503` or `504`. `POST`, `PUT`, `PATCH` and `DELETE` are never retried, because a request that timed out may already have been processed and repeating it could do the work twice. Read timeouts are not retried for the same reason, and a plain `500` is not retried because the service is running but broken. Retries stop early if they would push the request past the service's timeout.
- **Circuit breaker:** each service has its own breaker. After `CIRCUIT_FAILURE_THRESHOLD` failed requests in a row (default 5) it opens, and for `CIRCUIT_RECOVERY_SECONDS` (default 30) every request to that service is rejected at once with `503` and a `Retry-After` header, without calling the service. Then one trial request is let through: if it succeeds the breaker closes, if it fails the breaker opens again. A failure is a timeout, a connection or network error, or a `502`/`503`/`504` response. A request that was retried still counts once. Other services are not affected.
- Breaker state is kept in each gateway process's memory, so it resets on restart, and several gateway instances decide separately.

`GET /api/v1/services` (bearer token) lists the registered service names and timeouts, so a client can discover what it can call. Service URLs are internal and are never returned.

The demo service is registered as `hello` and exposes:

| Method | Path | Purpose |
|---|---|---|
| GET | `/hello` | Returns a greeting (optional `name` query parameter) |
| POST, PUT, PATCH | `/echo` | Echoes the JSON body back |
| DELETE | `/echo` | Returns a confirmation message |
| GET | `/slow` | Waits 15 seconds, useful for testing timeouts |

Gateway error responses:

| Status | Meaning |
|---|---|
| 401 | Missing, invalid, or revoked API key |
| 400 | Invalid path (dot segments or control characters) |
| 404 | Unknown service name |
| 409 | Username already taken, or active key limit reached |
| 429 | Rate limit exceeded |
| 502 | Downstream service unavailable or request failed |
| 503 | Circuit breaker open for that service (see `Retry-After`) |
| 504 | Downstream service timed out |

## Configuration

| Variable | Required | Description |
|---|---|---|
| `POSTGRES_PASSWORD` | Yes | Password for the `coreapi` database user |
| `SECRET_KEY` | Yes | Secret used to sign JWTs |
| `REFRESH_TOKEN_DAYS` | No | How long a login session lasts without being used, 1 to 90 (default `7`) |
| `DOWNSTREAM_SERVICES` | No | JSON object registering downstream services (see [Proxy routing](#proxy-routing)) |
| `DOWNSTREAM_TIMEOUT` | No | Default downstream timeout in seconds (default `10`) |
| `RETRY_MAX_ATTEMPTS` | No | Total attempts for a GET, 1 to 5 (default `3`; `1` turns retries off) |
| `RETRY_BACKOFF_SECONDS` | No | Base wait between attempts, doubled each time (default `0.1`) |
| `CIRCUIT_FAILURE_THRESHOLD` | No | Failed requests in a row that open a breaker (default `5`) |
| `CIRCUIT_RECOVERY_SECONDS` | No | How long a breaker stays open before a trial request (default `30`) |
| `LOG_LEVEL` | No | `DEBUG`, `INFO` (default), `WARNING`, `ERROR` or `CRITICAL` |
| `METRICS_TOKEN` | No | When set, `/metrics` requires `Authorization: Bearer <token>` |

Docker Compose sets `DATABASE_URL`, `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD`, and `DOWNSTREAM_HELLO_URL` (the demo service) for the gateway automatically. To add services, set `DOWNSTREAM_SERVICES` in `.env`, using the container-network hostnames. The same variables, plus `CORS_ORIGINS` (default `http://localhost:5173,http://127.0.0.1:5173`) and `SQL_ECHO`, are read by the app through `backend/app/config.py`, which fails at startup if `SECRET_KEY` or `DATABASE_URL` is missing.

## Observability

### Correlation IDs

Every response carries an `X-Correlation-ID` header. If the client sends one (letters, digits, `.`, `_`, `-`, up to 64 characters) it is kept. Anything else is replaced with a generated ID, because the value ends up in logs and in a header sent downstream. The same ID is forwarded to the downstream service and appears on every log line for that request, so one request can be followed across services.

```bash
curl -i http://localhost:8000/api/v1/proxy/hello/hello \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "X-Correlation-ID: demo-trace-42"
```

### Logs

Logs are written to standard output as one JSON object per line, so tools like `jq` and log aggregators can read them. Each request writes one access record. Query strings and headers are never logged, because they can contain secrets. Health and metrics probes are logged only at `DEBUG` so they do not bury real traffic.

```json
{"timestamp": "2026-11-28T13:27:55.994197+00:00", "level": "INFO", "logger": "gateway.access", "message": "request", "request_id": "899b7a2fbb6d4cfcae3eedd5dfd2e31f", "method": "GET", "path": "/api/v1/proxy/hello/hello", "status": 429, "duration_ms": 2.9}
```

Follow the logs with `docker compose logs -f gateway`, or filter them (`-R` and `fromjson?` skip the few plain-text lines uvicorn prints before the app starts): `docker compose logs gateway --no-log-prefix | jq -R 'fromjson? | select(.status >= 500)'`.

### Metrics

`GET /metrics` returns Prometheus text format:

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `gateway_http_requests_total` | counter | `method`, `route`, `status` | Requests handled by the gateway |
| `gateway_http_request_duration_seconds` | histogram | `method`, `route` | Time to answer a request |
| `gateway_upstream_requests_total` | counter | `service`, `outcome` | Downstream calls: `success`, `http_5xx`, `timeout`, `connect_error`, `request_error` |
| `gateway_upstream_request_duration_seconds` | histogram | `service` | Time spent waiting for a downstream service |
| `gateway_rate_limit_rejections_total` | counter | none | Requests rejected with 429 |
| `gateway_upstream_retries_total` | counter | `service` | Extra attempts made after a failed call |
| `gateway_circuit_rejections_total` | counter | `service` | Requests rejected because a breaker was open |
| `gateway_circuit_state` | gauge | `service` | Breaker state: 0 closed, 1 half-open, 2 open |
| `gateway_refresh_token_reuse_total` | counter | none | Already-used refresh tokens presented again (each ends a session) |
| `gateway_rate_limit_redis_errors_total` | counter | none | Times the limiter failed open because Redis was unavailable |

The `route` label is the route template (for example `/api/v1/proxy/{service}/{path:path}`), and any path that matches no route is labeled `unmatched`. Raw paths, API keys, and usernames are never used as labels, so scanners and clients cannot create unlimited metric series.

**Protect `/metrics` outside local development.** It is open by default. Set `METRICS_TOKEN` in `.env` to require a bearer token, or block the path at your reverse proxy. A Prometheus scrape config for a protected endpoint:

```yaml
scrape_configs:
  - job_name: core-api-gateway
    authorization:
      credentials: YOUR_METRICS_TOKEN
    static_configs:
      - targets: ["localhost:8000"]
```

Useful questions to ask of these metrics: error rate (`status=~"5.."` over all requests), slow downstream services (the upstream histogram), clients hitting their quota (rejections), and silent rate-limiter outages (the Redis error counter), and services that are failing (`gateway_circuit_state` at 2, or a rising retry count).

## Benchmarks

A [Locust](https://locust.io) load test lives in `benchmarks/`. These numbers are a snapshot from one small machine, meant to show where the gateway spends its time, not to promise capacity.

**Setup of the run below:** a cloud VM with 2 vCPUs (Intel Xeon, 2.1 GHz) and 8 GB RAM, Python 3.12. The load generator, gateway, demo downstream service, PostgreSQL and Redis all ran on that same machine and competed for the same two cores, which is similar to a laptop and unlike a real deployment. The gateway ran as one Uvicorn process with `LOG_LEVEL=WARNING` (INFO logging made no measurable difference: 229 vs 246 requests/s, within run-to-run noise). 32 simulated users each sent one request at a time with no pause, for 40 seconds after ramp-up, spread over 20 API keys with a raised quota. Every request was `GET /hello` on the demo service.

| Scenario | Requests/s | p50 | p95 | p99 | Failures |
|---|---|---|---|---|---|
| Demo service directly (baseline) | 2070 | 11 ms | 17 ms | 25 ms | 0 |
| Through the gateway, 1 worker | 241 | 120 ms | 260 ms | 360 ms | 0 |
| Through the gateway, 2 workers | 357 | 84 ms | 150 ms | 190 ms | 0 |
| Gateway answering `429` (key over quota) | 516 | 57 ms | 110 ms | 140 ms | 0 |

Repeating the 1-worker run gave 233, 246 and 241 requests/s, so expect about plus or minus 5% between runs.

**What the numbers say**

- **One worker is CPU-bound.** During the run the gateway process used about 90% of one core while the demo service used about a tenth of that. A proxied request costs roughly 4 ms of gateway CPU, against 0.5 ms for the demo service itself.
- **Where that time goes** (one 15-second `py-spy` profile, so approximate): about 40% in the HTTPX call to the downstream service, about 12% in the PostgreSQL lookup of the API key, and about 10% in Python's import machinery, called from inside HTTPX's dependency `httpcore` on every request. The rest is spread across FastAPI, the rate-limit script and logging.
- **Latency here is mostly queueing.** With 32 users and no pauses the gateway is saturated, so each request waits behind the others (32 users / 241 requests per second is about 130 ms). The latency of a single request on an idle gateway is far lower. Do not read the p50 as the cost of one request.
- **A rejected request is cheaper** (516 requests/s) because it does the key lookup and the Redis check but never calls the downstream service.
- **More workers help, but not linearly:** two workers gave about 48% more throughput, with the load generator, database and Redis sharing the same two cores. Note that metrics are per process (see Known Limitations).

**What this does not measure:** real network latency, a downstream service that does real work, large request bodies, runs longer than a minute, or a second machine for the load generator. It also says nothing about how many users the gateway "supports".

**Run it yourself** (the stack from Quick Start must be running, and `DATABASE_URL` in `.env` must reach the database, as for the integration tests):

```bash
cd backend
pip install -r ../benchmarks/requirements.txt
python ../benchmarks/prepare_keys.py        # makes test users with a large quota
cd ..
locust -f benchmarks/locustfile.py --headless -u 32 -r 32 -t 40s --reset-stats \
  --host http://127.0.0.1:8000 --csv benchmarks/results/gateway GatewayUser
python benchmarks/summarize.py benchmarks/results/gateway
```

Use `DirectUser` for the baseline and `RejectedUser` for the `429` scenario. For a fair run, set `LOG_LEVEL=WARNING`, close other heavy programs, and run it twice. When finished, `python ../benchmarks/prepare_keys.py --cleanup` (from `backend`) deletes the test users and keys.

## Run the Frontend

The React and Vite frontend is a development tool for trying the gateway: register and log in, generate and revoke API keys, send requests, and inspect responses. It is not part of the Compose services, so start the backend first.

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173. On the **Account & keys** screen, register, log in, and generate a key. The new key is shown once and loaded into the **Request builder**, where you can send a request. Your login tokens and keys are held in memory only, so refreshing the page logs you out. While you are signed in, the page renews the 30-minute access token by itself using the refresh token, and **Log out** also revokes the session on the gateway. To point it at a different gateway URL, copy `frontend/.env.example` to `frontend/.env.local` and set `VITE_API_BASE`.

```bash
npm run lint
npm run build
node --test "src/**/*.test.js"   # token-renewal logic; needs Node 22, no extra packages
```

## Run Tests

The suite has two parts:

- **Unit tests** need no running services. They use fake Redis and a mocked downstream.
- **Integration tests** (marked `integration`) need PostgreSQL, Redis, and the demo downstream service.

Set up a virtual environment first:

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

### Code style

The backend is checked with [Ruff](https://docs.astral.sh/ruff/) (lint and formatting, configured in `backend/ruff.toml`). CI runs both checks, so run them before you push:

```bash
ruff check .          # lint
ruff format .         # fix formatting
```

### Unit tests

The app's settings require `SECRET_KEY` and `DATABASE_URL` to be set, even though unit tests never connect to a database. Dummy values are enough:

```bash
export SECRET_KEY=unit-test-secret
export DATABASE_URL=postgresql+psycopg://u:p@127.0.0.1:1/none
python -m pytest -q -m "not integration"
unset SECRET_KEY DATABASE_URL
```

Run the `unset` afterwards. Leftover dummy values in your shell override your real `.env`.

### Full suite

The Compose database is not published to your machine, so create a `docker-compose.override.yml` next to `docker-compose.yml`. It is for local use only, so don't commit it. Port 5433 avoids a clash with a PostgreSQL that may already run locally on 5432:

```yaml
services:
  db:
    ports:
      - "127.0.0.1:5433:5432"
```

Add these lines to the `.env` file at the project root (use the same password as `POSTGRES_PASSWORD`). Make sure the file ends with a newline first:

```
DATABASE_URL=postgresql+psycopg://coreapi:YOUR_POSTGRES_PASSWORD@localhost:5433/core_api_gateway
REDIS_HOST=localhost
```

Start the services, wait until `docker compose ps` shows them all healthy, apply the migrations, and run the tests:

```bash
docker compose up -d
docker compose ps
cd backend
python -m alembic upgrade head
python -m pytest -q
```

All 235 tests should pass in about 30 seconds. The timeout test waits on the 15-second `/slow` endpoint.

The same backend and frontend checks run on every push through GitHub Actions (`.github/workflows/ci.yml`).

## Endpoints

| Method | Endpoint | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | None | Liveness check |
| GET | `/health/ready` | None | Readiness check (PostgreSQL and Redis) |
| GET | `/metrics` | Optional bearer token | Prometheus metrics (token required when `METRICS_TOKEN` is set) |
| POST | `/api/v1/auth/register` | None | Register a user |
| POST | `/api/v1/auth/login` | None | Log in and receive an access token and a refresh token |
| POST | `/api/v1/auth/refresh` | Refresh token | Exchange a refresh token for a new access token and refresh token |
| POST | `/api/v1/auth/logout` | Refresh token | Revoke a login session |
| GET | `/api/v1/auth/me` | Bearer token | Get the current user |
| POST | `/api/v1/keys/generate` | Bearer token | Generate an API key |
| GET | `/api/v1/keys` | Bearer token | List your API keys |
| DELETE | `/api/v1/keys/{key_id}` | Bearer token | Revoke one of your keys |
| GET | `/api/v1/services` | Bearer token | List the registered downstream services |
| GET | `/api/v1/test-api-key` | API key | Verify a key and show its quota |
| GET, POST, PUT, PATCH, DELETE | `/api/v1/proxy/{service}/{path}` | API key | Forward a request to a downstream service |

## Design Notes

- **No user enumeration:** login returns the same `401` for an unknown user and a wrong password, and always runs a bcrypt check so response time does not reveal which usernames exist.
- **Observable by design:** logs, metrics, and the correlation ID are added by one ASGI middleware, so no endpoint can forget them, and it is the outermost layer, so errors and CORS responses are covered too. Metric labels are bounded sets, never client-controlled values. A failed rate-limiter lookup is counted, because failing open is invisible to clients.
- **Safe proxying:** hop-by-hop headers and the client's `X-API-Key` and `Host` are not forwarded. Encoding and length headers are dropped from responses because HTTPX has already decoded the body.
- **Sliding-window rate limiting:** each allowed request is stored in a Redis sorted set, scored by its timestamp. A Lua script drops entries older than the window, counts the rest, and records the new request in one atomic step, so concurrent requests cannot exceed the quota. Redis supplies the clock, so several gateway instances stay consistent. Memory per key is bounded by the quota, and idle keys expire on their own. Compared with a fixed window, this stops a client from sending a full quota just before a reset and another just after. If Redis is down the limiter fails open and logs a warning, so a Redis outage does not take the gateway down.
- **Service registry:** downstream services are validated configuration, parsed once at startup into immutable objects. Service names become URL parts and metric labels, so they are restricted to a safe pattern, and the path is checked and re-encoded before it is joined to the service URL.
- **Fail fast, retry carefully:** a dead service would otherwise hold every request for the full timeout, so the breaker answers immediately and gives it time to recover, with a single trial request so a recovering service is not flooded. Retries are limited to idempotent requests and to failures where the work cannot have happened, and are budgeted against the service timeout.
- **Refresh token rotation:** a refresh token is a random secret stored only as a SHA-256 hash, so a database leak does not leak sessions. Each use retires the token and issues the next one in the same session. A retired token presented again revokes the whole session, which limits what a stolen copy can do. The token row is locked while it is checked, so two simultaneous requests with one token cannot both succeed (the second is treated as a replay, which also means a client that sends the same refresh twice at once will be logged out). Expired tokens of a user are deleted when that user logs in.
- **Race-safe key limit:** the per-user key cap is enforced under a row lock, so concurrent requests cannot exceed it.
- **Timestamps:** stored as timezone-aware UTC.
- **Containers:** the gateway and downstream run as a non-root user with all Linux capabilities dropped. The gateway healthcheck uses the liveness endpoint, so a Redis outage does not mark it unhealthy.

## Troubleshooting

- **Compose says `POSTGRES_PASSWORD` is not set:** create `.env` from `.env.example` and set the value.
- **Database connection errors after changing the password:** the old password is stored in the data volume. Run `docker compose down -v` to recreate it (this deletes local data), then start again and re-run migrations.
- **Tests fail with `column ... does not exist`:** the database the tests use has not been migrated. Run `python -m alembic upgrade head` from `backend`. The container's database and the one your tests use can be different servers.
- **Integration tests return 502 right after startup:** the downstream service is still starting. Wait a few seconds and rerun.
- **Port 8000 or 5173 already in use:** stop the other process, or change the published port.
- **`address already in use` for port 6379 (or 8000, 8001):** another process holds it, such as a local Redis or a second copy of this project. Run `sudo ss -ltnp | grep 6379` to find it and stop it.
- **Testing a second copy of the project in a folder with the same name:** Docker treats both as one project and reuses the same database volume, so a new password fails to log in. Run Compose with a different project name (`docker compose -p other-name ...`) instead of deleting the volume.
- **Frontend shows a network error:** check that the gateway is running and that the frontend origin is in `CORS_ORIGINS`.
- **429 responses during manual testing:** wait for the number of seconds in the `Retry-After` header.

## Known Limitations

- Rate limiting stores one entry per allowed request, which suits quotas in the tens or hundreds per window. Very large quotas would need a counter-based approach such as a token bucket.
- Services are registered through an environment variable, so adding one needs a restart. There is no dynamic registration or load balancing across several instances of one service.
- Revoked keys are kept in the database (soft delete), and there is no cleanup job.
- No password reset (it would need email delivery). Access tokens cannot be revoked: after logout they stay valid for up to 30 minutes. A session lasts 7 days from its last refresh, with no absolute maximum.
- Circuit breaker state is per process (see Proxy routing), and retries add load to a struggling service, which is why they are few and use backoff.
- Throughput is limited by a single Python process per worker (see [Benchmarks](#benchmarks)). The API key is looked up in PostgreSQL on every request; caching it would be faster but would delay the effect of revoking a key.
- Metrics are kept in each process's memory and reset when it restarts. Running several worker processes would need Prometheus multiprocess mode.
- Logs go to standard output only. Shipping them to an aggregator, and distributed tracing, are not included.
- Designed for local development, not production use. The gateway speaks plain HTTP. In a real deployment, TLS would be terminated by a reverse proxy or load balancer in front of it (Caddy, nginx, a cloud load balancer); none is included here.

## License

MIT. See [LICENSE](LICENSE).
