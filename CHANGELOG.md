# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [1.0.0] - 2026-12-01

First tagged release. It covers the original gateway, its cleanup, and a round of improvements
that removed most of the limitations listed in the earlier README.

### Added

- **Sliding-window rate limiting.** A Redis sorted set and one atomic Lua script per check, with Redis as the clock. `429` responses carry `Retry-After`. If Redis is down the limiter fails open, logs a warning, and counts the error in a metric.
- **Observability.** JSON logs, a validated `X-Correlation-ID` on every request (forwarded to downstream services), and Prometheus metrics at `/metrics`, with an optional `METRICS_TOKEN`. Metric labels use route templates, so they stay bounded.
- **Multiple downstream services.** Register any number with `DOWNSTREAM_SERVICES` (JSON), each with an optional timeout. Names, URLs and timeouts are validated at startup. `GET /api/v1/services` lists the names.
- **Safer proxy paths.** Dot segments (including encoded ones) return `400`, and special characters stay inside the path instead of changing the URL.
- **Circuit breakers and retries.** One breaker per service (closed, open, half-open with a single trial request). `GET` requests are retried with exponential backoff and jitter; unsafe methods never are. An open breaker answers `503` with `Retry-After`.
- **Refresh tokens.** Random, stored only as SHA-256 hashes, rotated on every use. Reusing a retired token ends that login session. `POST /api/v1/auth/refresh` and `POST /api/v1/auth/logout`.
- **Load tests.** Locust scenarios and key-preparation script in `benchmarks/`, with a Benchmarks section that states how and where the numbers were measured.
- **Frontend.** Account screen with API keys hidden by default, silent renewal of the access token, and a Log out that revokes the session. Unit tests for the renewal logic.
- **Tooling.** Ruff lint and format checks in CI, a frontend test step, architecture and request-flow diagrams, and screenshots in the README.

### Changed

- Login now also returns a `refresh_token`. Existing clients that ignore unknown fields keep working.
- The rate-limit key prefix is `ratelimit:sw:`, so old fixed-window counters are ignored and simply expire.
- Older files were reformatted, and error responses use `raise ... from None`.
- `DOWNSTREAM_HELLO_URL` still works and registers the `hello` service.

### Fixed

- The "Duplicate Operation ID" warning in the API docs: each proxy method now has its own route.
- A client that disconnected while sending its body caused a `500` and a stack trace in the logs. It is now a quiet `499`.

### Upgrading

Run the new database migration after pulling:

```bash
docker compose up --build -d
docker compose exec gateway alembic upgrade head
```

New optional settings: `DOWNSTREAM_SERVICES`, `RETRY_MAX_ATTEMPTS`, `RETRY_BACKOFF_SECONDS`,
`CIRCUIT_FAILURE_THRESHOLD`, `CIRCUIT_RECOVERY_SECONDS`, `REFRESH_TOKEN_DAYS`, `LOG_LEVEL`,
`METRICS_TOKEN`. See the Configuration table in the README.

### Known limitations

Password reset, cleanup of old revoked keys, and TLS termination are not included. Circuit
breaker state and metrics are per process. See the README for the full list.
