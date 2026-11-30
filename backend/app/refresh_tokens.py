"""Refresh tokens: long-lived logins that can be revoked.

Access tokens (JWTs) are short-lived and stateless. A refresh token is a random
secret, stored hashed, that can be exchanged for a new access token. Because it
lives in the database it can be revoked, which a JWT cannot.
"""

import hashlib
import logging
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import delete, select, update

from app.config import settings
from app.metrics import REFRESH_TOKEN_REUSE
from app.models import RefreshToken, utc_now

logger = logging.getLogger("gateway.security")


class InvalidRefreshToken(Exception):
    """Unknown, expired, revoked or replayed. The caller must not say which."""


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _add(db, user_id: int, family_id: str) -> str:
    raw = secrets.token_urlsafe(32)
    db.add(
        RefreshToken(
            user_id=user_id,
            token_hash=hash_refresh_token(raw),
            family_id=family_id,
            expires_at=utc_now() + timedelta(days=settings.refresh_token_days),
        )
    )
    return raw


async def _revoke_family(db, family_id: str) -> None:
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utc_now())
    )


async def start_session(db, user_id: int) -> str:
    """Create the first refresh token of a new login and return it."""
    # Housekeeping that stays cheap: only this user's expired rows are touched.
    # Retired tokens are kept until they expire, because replay detection needs them.
    await db.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.expires_at < utc_now()
        )
    )
    raw = _add(db, user_id, uuid.uuid4().hex)
    await db.commit()
    return raw


async def rotate(db, raw: str) -> tuple[int, str]:
    """Retire a refresh token and return (user_id, a new refresh token).

    The row is locked while it is checked, so two requests presenting the same
    token cannot both succeed: the second one sees it already retired.
    """
    row = (
        await db.execute(
            select(RefreshToken)
            .where(RefreshToken.token_hash == hash_refresh_token(raw))
            .with_for_update()
        )
    ).scalar_one_or_none()

    if row is None:
        raise InvalidRefreshToken

    if row.revoked_at is not None:
        # A retired token came back: the real client or a thief holds a stale
        # copy, and there is no way to tell which. End the whole session.
        await _revoke_family(db, row.family_id)
        await db.commit()
        REFRESH_TOKEN_REUSE.inc()
        logger.warning(
            "Refresh token reuse detected, session revoked",
            extra={"user_id": row.user_id},
        )
        raise InvalidRefreshToken

    if row.expires_at <= utc_now():
        raise InvalidRefreshToken

    row.revoked_at = utc_now()
    new_raw = _add(db, row.user_id, row.family_id)
    await db.commit()
    return row.user_id, new_raw


async def end_session(db, raw: str) -> None:
    """Revoke the session a refresh token belongs to. Unknown tokens are ignored."""
    row = (
        await db.execute(
            select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(raw))
        )
    ).scalar_one_or_none()
    if row is not None:
        await _revoke_family(db, row.family_id)
        await db.commit()
