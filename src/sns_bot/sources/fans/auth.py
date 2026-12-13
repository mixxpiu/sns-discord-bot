"""FANS authentication and atomic token rotation manager."""

import logging
from datetime import UTC, datetime, timedelta

import httpx
import jwt

from sns_bot.config import Settings
from sns_bot.storage.db import AuthSession, Database

logger = logging.getLogger(__name__)

SOURCE_NAME = "fans"
REFRESH_URL = "https://api.app.fans/account/auth/refresh"


class FansAuthExpiredError(RuntimeError):
    """Raised when the FANS session is missing, revoked, or expired."""


def decode_jwt_exp(token: str) -> datetime:
    """Decode JWT `exp` claim without signature verification."""
    payload = jwt.decode(token, options={"verify_signature": False})
    exp = payload.get("exp")
    if exp is None:
        raise ValueError("JWT is missing 'exp' claim")
    return datetime.fromtimestamp(float(exp), tz=UTC)


class FansAuthManager:
    """Manages FANS access/refresh token lifecycle with atomic SQLite persistence."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def bootstrap(
        self,
        access_token: str,
        refresh_token: str | None,
        client_uuid: str,
    ) -> AuthSession:
        """Store initial or re-authenticated FANS credentials into SQLite."""
        exp_dt = decode_jwt_exp(access_token)
        self.db.save_auth_session_atomic(
            source=SOURCE_NAME,
            access_token=access_token.strip(),
            refresh_token=refresh_token.strip() if refresh_token else None,
            client_uuid=client_uuid.strip(),
            expires_at=exp_dt.isoformat(),
            status="ACTIVE",
        )
        session = self.db.get_auth_session(SOURCE_NAME)
        assert session is not None
        logger.info("Bootstrapped FANS session (expires_at=%s)", session.expires_at)
        return session

    def get_valid_access_token(self, http_client: httpx.Client) -> str:
        """Return a valid access token, refreshing proactively if near expiry."""
        session = self.db.get_auth_session(SOURCE_NAME)
        if session is None:
            raise FansAuthExpiredError(
                "No FANS session found in DB. Run `uv run sns-bot bootstrap-fans` first."
            )
        if session.status == "EXPIRED":
            raise FansAuthExpiredError(
                "FANS session is marked EXPIRED. "
                "Run `uv run sns-bot bootstrap-fans` to re-authenticate."
            )

        expires_at = datetime.fromisoformat(session.expires_at)
        now = datetime.now(UTC)
        remaining = expires_at - now
        threshold = timedelta(seconds=self.settings.fans_refresh_threshold_seconds)

        if remaining > threshold:
            return session.access_token

        logger.info(
            "FANS access token expiring soon (remaining=%ds <= %ds), refreshing...",
            max(0, int(remaining.total_seconds())),
            self.settings.fans_refresh_threshold_seconds,
        )
        refreshed = self.refresh_session(http_client, session)
        return refreshed.access_token

    def refresh_session(self, http_client: httpx.Client, session: AuthSession) -> AuthSession:
        """Call /account/auth/refresh and atomically persist rotated tokens."""
        files: dict[str, tuple[None, str]] = {
            "clientUuid": (None, session.client_uuid),
        }
        if session.access_token:
            files["accessToken"] = (None, session.access_token)
        if session.refresh_token:
            files["refreshToken"] = (None, session.refresh_token)

        headers = {
            "j-context": "web",
            "j-client-version": self.settings.fans_client_version,
            "j-language": self.settings.fans_language,
            "j-guid": session.client_uuid,
            "origin": "https://app.fans",
            "referer": "https://app.fans/",
        }

        resp = http_client.post(REFRESH_URL, files=files, headers=headers)
        if resp.status_code == 401:
            self.db.mark_auth_expired(SOURCE_NAME)
            logger.critical(
                "FANS session expired/revoked (HTTP 401 on refresh). "
                "Polling halted. Run `uv run sns-bot bootstrap-fans` to re-authenticate."
            )
            raise FansAuthExpiredError("FANS refresh returned 401; session marked EXPIRED")

        resp.raise_for_status()
        data = resp.json()
        new_access = data.get("accessToken")
        new_refresh = data.get("refreshToken") or session.refresh_token
        if not new_access:
            raise RuntimeError("FANS refresh response missing accessToken")

        exp_dt = decode_jwt_exp(new_access)
        self.db.save_auth_session_atomic(
            source=SOURCE_NAME,
            access_token=new_access,
            refresh_token=new_refresh,
            client_uuid=session.client_uuid,
            expires_at=exp_dt.isoformat(),
            status="ACTIVE",
        )
        updated = self.db.get_auth_session(SOURCE_NAME)
        assert updated is not None
        logger.info("Successfully rotated FANS session (new expires_at=%s)", updated.expires_at)
        return updated
