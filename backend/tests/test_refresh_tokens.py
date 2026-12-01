import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from prometheus_client import REGISTRY

from app.config import settings

pytestmark = pytest.mark.integration

PASSWORD = "TestPass123!"


@contextmanager
def database():
    """A plain synchronous connection, for checking and editing rows directly."""
    dsn = settings.database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield conn


def sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


@pytest.fixture
def login(client, register_user):
    """Factory: log a (new or given) user in and return the whole JSON body."""

    def make(user=None):
        username, password = user or register_user()
        response = client.post(
            "/api/v1/auth/login", json={"username": username, "password": password}
        )
        assert response.status_code == 200
        return response.json()

    return make


def refresh(client, token):
    return client.post("/api/v1/auth/refresh", json={"refresh_token": token})


def me(client, access_token):
    return client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {access_token}"})


# --- Login ---------------------------------------------------------------------


def test_login_returns_a_refresh_token_next_to_the_access_token(client, login):
    body = login()

    assert body["access_token"]
    assert len(body["refresh_token"]) >= 40
    assert me(client, body["access_token"]).status_code == 200


def test_every_login_gets_a_different_refresh_token(login, register_user):
    user = register_user()

    assert login(user)["refresh_token"] != login(user)["refresh_token"]


def test_only_a_hash_of_the_refresh_token_is_stored(login):
    token = login()["refresh_token"]

    with database() as conn:
        stored = [row[0] for row in conn.execute("SELECT token_hash FROM refresh_tokens")]

    assert sha256(token) in stored
    assert token not in stored


def test_a_refresh_token_lasts_the_configured_number_of_days(login):
    token = login()["refresh_token"]

    with database() as conn:
        (expires_at,) = conn.execute(
            "SELECT expires_at FROM refresh_tokens WHERE token_hash = %s", (sha256(token),)
        ).fetchone()

    expected = datetime.now(UTC) + timedelta(days=settings.refresh_token_days)
    assert abs(expires_at - expected) < timedelta(minutes=2)


def test_logging_in_removes_that_users_expired_tokens(client, register_user, login):
    user = register_user()
    old = login(user)["refresh_token"]
    with database() as conn:
        conn.execute(
            "UPDATE refresh_tokens SET expires_at = now() - interval '1 day' WHERE token_hash = %s",
            (sha256(old),),
        )

    login(user)

    with database() as conn:
        remaining = conn.execute(
            "SELECT count(*) FROM refresh_tokens WHERE token_hash = %s", (sha256(old),)
        ).fetchone()[0]
    assert remaining == 0


# --- Refreshing -----------------------------------------------------------------


def test_a_refresh_token_can_be_exchanged_for_new_tokens(client, login):
    first = login()

    response = refresh(client, first["refresh_token"])

    assert response.status_code == 200
    body = response.json()
    assert body["refresh_token"] != first["refresh_token"]  # rotated
    assert me(client, body["access_token"]).status_code == 200


def test_the_new_refresh_token_works_too(client, login):
    first = login()
    second = refresh(client, first["refresh_token"]).json()

    third = refresh(client, second["refresh_token"])

    assert third.status_code == 200


def test_a_used_refresh_token_cannot_be_used_again(client, login):
    first = login()
    refresh(client, first["refresh_token"])

    again = refresh(client, first["refresh_token"])

    assert again.status_code == 401
    assert again.json()["detail"] == "Invalid refresh token"


def test_reusing_an_old_token_signs_out_the_whole_session(client, login):
    # If an old token is replayed, either the client or a thief holds a stale
    # copy. The gateway cannot tell which, so it ends the session for both.
    first = login()
    second = refresh(client, first["refresh_token"]).json()

    assert refresh(client, first["refresh_token"]).status_code == 401  # replay

    assert (
        refresh(client, second["refresh_token"]).status_code == 401
    )  # legitimate token revoked too


def test_replaying_a_token_is_counted_and_logged(client, login, caplog):
    first = login()
    refresh(client, first["refresh_token"])
    before = REGISTRY.get_sample_value("gateway_refresh_token_reuse_total") or 0.0

    with caplog.at_level("WARNING"):
        refresh(client, first["refresh_token"])

    assert REGISTRY.get_sample_value("gateway_refresh_token_reuse_total") == before + 1
    assert any("reuse" in record.getMessage().lower() for record in caplog.records)
    assert first["refresh_token"] not in caplog.text


def test_reuse_only_ends_that_session_not_the_users_other_logins(client, login, register_user):
    user = register_user()
    laptop = login(user)
    phone = login(user)
    refresh(client, laptop["refresh_token"])
    refresh(client, laptop["refresh_token"])  # replay on the laptop session

    assert refresh(client, phone["refresh_token"]).status_code == 200


@pytest.mark.parametrize("token", ["", "garbage", "x" * 43, "cg_" + "a" * 43])
def test_unknown_tokens_are_rejected_with_the_same_answer(client, token):
    response = refresh(client, token)

    assert response.status_code in (401, 422)
    if response.status_code == 401:
        assert response.json()["detail"] == "Invalid refresh token"


def test_an_expired_refresh_token_is_rejected(client, login):
    token = login()["refresh_token"]
    with database() as conn:
        conn.execute(
            "UPDATE refresh_tokens SET expires_at = now() - interval '1 second' "
            "WHERE token_hash = %s",
            (sha256(token),),
        )

    response = refresh(client, token)

    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid refresh token"


def test_an_access_token_is_not_accepted_as_a_refresh_token(client, login):
    assert refresh(client, login()["access_token"]).status_code == 401


def test_a_refresh_token_is_not_accepted_as_an_access_token(client, login):
    assert me(client, login()["refresh_token"]).status_code == 401


def test_missing_or_oversized_input_is_a_validation_error(client):
    assert client.post("/api/v1/auth/refresh", json={}).status_code == 422
    assert refresh(client, "x" * 5000).status_code == 422


def test_simultaneous_use_of_one_token_never_gives_out_two_sessions(client, login):
    # Repeated with fresh tokens, because a missing lock only shows up when the
    # requests happen to overlap.
    for _ in range(8):
        token = login()["refresh_token"]

        with ThreadPoolExecutor(max_workers=16) as pool:
            codes = sorted(
                pool.map(lambda _, token=token: refresh(client, token).status_code, range(16))
            )

        # The row lock lets exactly one request win. The rest look like replays.
        assert codes.count(200) == 1, codes
        assert codes.count(401) == 15, codes


# --- Logging out ---------------------------------------------------------------------


def test_logout_makes_the_refresh_token_useless(client, login):
    token = login()["refresh_token"]

    response = client.post("/api/v1/auth/logout", json={"refresh_token": token})

    assert response.status_code == 204
    assert refresh(client, token).status_code == 401


def test_logout_also_revokes_tokens_obtained_by_refreshing(client, login):
    first = login()
    newest = refresh(client, first["refresh_token"]).json()["refresh_token"]

    client.post("/api/v1/auth/logout", json={"refresh_token": newest})

    assert refresh(client, newest).status_code == 401


def test_logout_only_ends_one_session(client, login, register_user):
    user = register_user()
    laptop = login(user)
    phone = login(user)

    client.post("/api/v1/auth/logout", json={"refresh_token": laptop["refresh_token"]})

    assert refresh(client, phone["refresh_token"]).status_code == 200


def test_logout_always_answers_204_so_it_reveals_nothing(client, login):
    token = login()["refresh_token"]

    for body in (token, token, "unknown-token-value"):
        assert client.post("/api/v1/auth/logout", json={"refresh_token": body}).status_code == 204
