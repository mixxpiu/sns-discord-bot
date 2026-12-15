"""X (Twitter) client using tweety-ns get_list_tweets."""

import asyncio
import base64
import logging
from collections.abc import Callable
from datetime import datetime

import httpx
import tweety.transaction as tweety_tx
from tweety import TwitterAsync

from sns_bot.config import Settings
from sns_bot.models import Post
from sns_bot.sources.x.mapper import SOURCE_NAME, tweet_to_post

logger = logging.getLogger(__name__)


def _apply_tweety_tx_patch() -> None:
    """Guard against X homepage HTML changes breaking tweety's TransactionGenerator."""
    if getattr(tweety_tx.TransactionGenerator.__init__, "_sns_bot_patched", False):
        return

    orig_init = tweety_tx.TransactionGenerator.__init__

    def _patched_init(self, home_page_html):  # type: ignore[no-untyped-def]
        try:
            orig_init(self, home_page_html)
        except Exception:
            self.DEFAULT_ROW_INDEX = 0
            self.DEFAULT_KEY_BYTES_INDICES = [0, 1, 2]
            self.key = "AAAA"
            self.key_bytes = list(base64.b64decode(b"AAAA"))
            self.animation_key = "0" * 64

    _patched_init._sns_bot_patched = True  # type: ignore[attr-defined]
    tweety_tx.TransactionGenerator.__init__ = _patched_init


class XAuthError(RuntimeError):
    """Raised when X session/auth_token authentication fails."""


class XClient:
    """SourceAdapter implementation for X (Twitter) Lists via tweety-ns."""

    name = SOURCE_NAME

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        _apply_tweety_tx_patch()

    async def _authenticate(self, app: TwitterAsync) -> None:
        try:
            await app.connect()
            if app.user is not None:
                return
        except Exception as exc:
            logger.debug("Saved X session connect failed, trying auth_token: %s", exc)

        if self._settings.x_auth_token:
            try:
                cookies = await self._bootstrap_cookies_from_x(self._settings.x_auth_token)
                if cookies.get("ct0"):
                    await app.load_cookies(cookies)
                else:
                    await app.load_auth_token(self._settings.x_auth_token)
                return
            except Exception as exc:
                raise XAuthError(f"X auth_token authentication failed: {exc}") from exc

        raise XAuthError("X is not authenticated: set X_AUTH_TOKEN in .env")

    async def _bootstrap_cookies_from_x(self, auth_token: str) -> dict[str, str]:
        """Fetch ct0 and guest cookies from x.com (avoids business.x.com Cloudflare gate)."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }
        async with httpx.AsyncClient(
            headers=headers, timeout=15.0, follow_redirects=True
        ) as client:
            resp = await client.get("https://x.com", cookies={"auth_token": auth_token})
            cookies: dict[str, str] = {"auth_token": auth_token}
            for k, v in resp.cookies.items():
                cookies[k] = v
            return cookies

    async def _fetch_list_tweets(self, list_id: str) -> list:
        self._settings.x_session_path.parent.mkdir(parents=True, exist_ok=True)
        app = TwitterAsync(str(self._settings.x_session_path))
        await self._authenticate(app)
        return list(await app.get_list_tweets(list_id, pages=1))

    def fetch_posts(
        self,
        is_known_post: Callable[[str], bool] | None = None,
    ) -> list[Post]:
        list_id = self._settings.x_resolved_list_id
        if not list_id:
            raise ValueError("X_LIST_ID is not configured")

        raw_tweets = asyncio.run(self._fetch_list_tweets(list_id))
        posts: list[Post] = []
        seen_ids: set[str] = set()

        for tweet in raw_tweets:
            tid = str(getattr(tweet, "id", ""))
            edit_control = getattr(tweet, "edit_control", None)
            edit_ids = [str(x) for x in (getattr(edit_control, "tweet_ids", None) or []) if x]
            all_ids = [tid, *[eid for eid in edit_ids if eid != tid]]
            if not tid or any(eid in seen_ids for eid in all_ids):
                continue
            seen_ids.update(all_ids)

            if not self._settings.x_include_retweets and getattr(tweet, "is_retweet", False):
                continue
            if not self._settings.x_include_replies and getattr(tweet, "is_reply", False):
                continue

            if is_known_post is not None and any(is_known_post(eid) for eid in all_ids):
                continue

            post = tweet_to_post(tweet)
            if post is None:
                logger.info("Skipped X tweet %s (contains YouTube/TikTok link)", tid)
                continue

            posts.append(post)

        posts.sort(
            key=lambda p: datetime.fromisoformat(p.published_at.replace("Z", "+00:00")),
            reverse=True,
        )
        return posts
