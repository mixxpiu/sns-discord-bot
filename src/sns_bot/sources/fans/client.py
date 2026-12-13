"""FANS GraphQL client for CommunityPostList."""

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from sns_bot.config import Settings
from sns_bot.models import Post
from sns_bot.sources.fans.auth import SOURCE_NAME, FansAuthExpiredError, FansAuthManager
from sns_bot.sources.fans.mapper import map_fans_post

logger = logging.getLogger(__name__)

GRAPHQL_URL = "https://api.app.fans/graphql"

COMMUNITY_POST_LIST_QUERY = """
query CommunityPostList($filter: PostFilterInput, $sort: PostSortInput, $page: PageInput) {
  posts(filter: $filter, sort: [$sort], page: $page) {
    objects {
      id
      slug
      status
      visibilityStatus
      body
      bodyBlocks {
        category
        text {
          content
        }
      }
      firstActivatedAt
      likeCount
      commentCount
      member {
        nickname
        artist {
          id
          code
        }
      }
      premium {
        id
        code
        name
      }
      attachments {
        __typename
        ... on Image {
          url
          thumbnailUrl(mode: THUMBNAIL, width: 630)
          key
          mime
        }
        ... on Video {
          url
          m3u8Url
          thumbnailUrl(mode: THUMBNAIL, width: 630)
          key
          duration
          mime
        }
        ... on Audio {
          url
          key
          duration
          mime
          size
        }
      }
    }
    page {
      endCursor
      hasNext
    }
  }
}
""".strip()


class TransientFansError(RuntimeError):
    """Retryable FANS API error (rate limit, 5xx, network)."""


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, (TransientFansError, httpx.TimeoutException, httpx.NetworkError))


class FansClient:
    """Fetches artist posts from FANS GraphQL API."""

    name = SOURCE_NAME

    def __init__(
        self,
        settings: Settings,
        auth_manager: FansAuthManager,
        http_client: httpx.Client,
    ) -> None:
        self.settings = settings
        self.auth_manager = auth_manager
        self.http_client = http_client

    @retry(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=20),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def _post_graphql(
        self,
        access_token: str,
        client_uuid: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        headers = {
            "content-type": "application/json",
            "authorization": f"Bearer {access_token}",
            "j-operation-type": "query",
            "j-context": "web",
            "j-client-version": self.settings.fans_client_version,
            "j-language": self.settings.fans_language,
            "j-guid": client_uuid,
            "origin": "https://app.fans",
            "referer": "https://app.fans/",
        }
        resp = self.http_client.post(GRAPHQL_URL, json=payload, headers=headers)
        if resp.status_code == 401:
            raise httpx.HTTPStatusError("Unauthorized", request=resp.request, response=resp)
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientFansError(f"FANS GraphQL HTTP {resp.status_code}")
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            raise RuntimeError(f"FANS GraphQL returned errors: {body['errors']}")
        return body

    def _query_page(
        self,
        access_token: str,
        client_uuid: str,
        first: int,
        after: str | None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        page_input: dict[str, Any] = {"first": first}
        if after:
            page_input["after"] = after

        payload = {
            "operationName": "CommunityPostList",
            "variables": {
                "filter": {
                    "category_Overlap": [self.settings.fans_category],
                    "group_Overlap": [self.settings.fans_group_id],
                },
                "page": page_input,
                "sort": {"type": "FIRST_ACTIVATED_AT", "direction": "DESC"},
            },
            "query": COMMUNITY_POST_LIST_QUERY,
        }

        try:
            body = self._post_graphql(access_token, client_uuid, payload)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 401:
                raise
            # Attempt a single refresh if GraphQL rejected the current token
            session = self.auth_manager.db.get_auth_session(SOURCE_NAME)
            if session is None:
                raise FansAuthExpiredError("FANS session missing") from exc
            refreshed = self.auth_manager.refresh_session(self.http_client, session)
            body = self._post_graphql(refreshed.access_token, refreshed.client_uuid, payload)

        posts_data = body["data"]["posts"]
        objects = posts_data.get("objects") or []
        page_info = posts_data.get("page") or {}
        return objects, page_info.get("endCursor"), bool(page_info.get("hasNext"))

    def fetch_posts(
        self,
        is_known_post: Callable[[str], bool] | None = None,
        first: int = 10,
        max_pages: int = 5,
    ) -> list[Post]:
        """Fetch latest posts, paginating for catch-up until a known post is found."""
        access_token = self.auth_manager.get_valid_access_token(self.http_client)
        session = self.auth_manager.db.get_auth_session(SOURCE_NAME)
        client_uuid = session.client_uuid if session else ""

        collected: list[Post] = []
        after: str | None = None

        for page_idx in range(max_pages):
            objects, end_cursor, has_next = self._query_page(
                access_token=access_token,
                client_uuid=client_uuid,
                first=first,
                after=after,
            )
            if not objects:
                break

            hit_known = False
            for raw in objects:
                post = map_fans_post(raw, group_code=self.settings.fans_group_code)
                collected.append(post)
                if is_known_post and is_known_post(post.post_id):
                    hit_known = True

            if hit_known or not has_next or not end_cursor or is_known_post is None:
                break

            after = end_cursor
            if page_idx + 1 < max_pages:
                time.sleep(0.7)

        return collected
