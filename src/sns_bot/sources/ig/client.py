"""Instagram client using instagrapi (session-based, feed posts only)."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from instagrapi import Client

from sns_bot.config import Settings
from sns_bot.models import Post
from sns_bot.sources.ig.mapper import SOURCE_NAME, ig_media_to_post

logger = logging.getLogger(__name__)


class IGAuthError(RuntimeError):
    """Raised when Instagram session loading/authentication fails."""


class IGClient:
    """SourceAdapter implementation for Instagram feed posts via instagrapi."""

    name = SOURCE_NAME

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._user_id_cache: dict[str, str] = {}

    def _build_client(self) -> Client:
        cl = Client()
        cl.delay_range = [1, 3]
        session_path = self._settings.ig_session_path

        if session_path.exists():
            try:
                cl.load_settings(session_path)
                return cl
            except Exception as exc:
                raise IGAuthError(f"Failed loading IG session {session_path}: {exc}") from exc

        if self._settings.ig_session_id:
            try:
                cl.login_by_sessionid(self._settings.ig_session_id)
                session_path.parent.mkdir(parents=True, exist_ok=True)
                cl.dump_settings(session_path)
                return cl
            except Exception as exc:
                raise IGAuthError(f"IG sessionid login failed: {exc}") from exc

        raise IGAuthError(
            f"Instagram session not found at {session_path}; set IG_SESSION_ID or create session"
        )

    def fetch_posts(
        self,
        is_known_post: Callable[[str], bool] | None = None,
    ) -> list[Post]:
        usernames = self._settings.ig_tracked_usernames
        if not usernames:
            raise ValueError("IG_USERNAMES is not configured")

        cl = self._build_client()
        max_age = timedelta(hours=max(1, self._settings.ig_max_post_age_hours))
        cutoff = datetime.now(UTC) - max_age

        posts: list[Post] = []
        seen_ids: set[str] = set()

        for username in usernames:
            user_id = self._user_id_cache.get(username)
            if not user_id:
                user_id = str(cl.user_id_from_username(username))
                self._user_id_cache[username] = user_id

            medias = cl.user_medias(user_id, amount=10)
            for media in medias:
                post = ig_media_to_post(media, fallback_username=username)
                if post is None:
                    continue
                if not post.post_id or post.post_id in seen_ids:
                    continue
                seen_ids.add(post.post_id)

                if is_known_post is not None:
                    if is_known_post(post.post_id):
                        continue
                    try:
                        published_dt = datetime.fromisoformat(
                            post.published_at.replace("Z", "+00:00")
                        )
                        if published_dt < cutoff:
                            logger.info(
                                "Skipped old/pinned IG post %s (taken_at=%s)",
                                post.post_id,
                                post.published_at,
                            )
                            continue
                    except ValueError:
                        pass

                posts.append(post)

        posts.sort(
            key=lambda p: datetime.fromisoformat(p.published_at.replace("Z", "+00:00")),
            reverse=True,
        )
        return posts
