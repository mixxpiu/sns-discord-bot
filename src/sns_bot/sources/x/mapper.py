"""Map tweety-ns Tweet objects to normalized Post models with filtering and hashtag parsing."""

import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from sns_bot.models import MediaItem, MediaType, Post
from sns_bot.sources.text_utils import extract_member_codes, strip_hashtags

SOURCE_NAME = "x"

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_IGNORED_LINK_HOSTS = (
    "youtube.com",
    "youtu.be",
    "tiktok.com",
)


def _is_ignored_external_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return any(host == domain or host.endswith(f".{domain}") for domain in _IGNORED_LINK_HOSTS)


def _pick_best_mp4_url(media: Any) -> str | None:
    streams = getattr(media, "streams", None) or []
    best_url: str | None = None
    best_score = -1
    for stream in streams:
        ctype = str(getattr(stream, "content_type", "") or "").lower()
        if "mp4" not in ctype:
            continue
        url = getattr(stream, "url", None)
        if not url:
            continue
        res = str(getattr(stream, "res", "") or "")
        score = 0
        if "x" in res:
            try:
                w, h = res.split("x", 1)
                score = int(w) * int(h)
            except ValueError:
                score = 0
        if score == 0:
            score = int(getattr(stream, "bitrate", 0) or 0)
        if score >= best_score:
            best_score = score
            best_url = str(url)
    return best_url


def _extract_media_items(tweet: Any) -> list[MediaItem]:
    items: list[MediaItem] = []
    media_list = getattr(tweet, "media", None) or []
    for m in media_list:
        mtype = str(getattr(m, "type", "") or "").lower()
        thumb = getattr(m, "media_url_https", None)
        if mtype in ("video", "animated_gif"):
            mp4_url = _pick_best_mp4_url(m)
            if mp4_url or thumb:
                items.append(
                    MediaItem(
                        media_type=MediaType.VIDEO,
                        url=mp4_url,
                        thumbnail_url=thumb,
                        mime="video/mp4",
                    )
                )
        else:
            if thumb:
                items.append(
                    MediaItem(
                        media_type=MediaType.IMAGE,
                        url=thumb,
                        thumbnail_url=thumb,
                    )
                )
    return items


def _to_iso_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if value:
        return str(value)
    return datetime.now(UTC).isoformat()


def tweet_to_post(tweet: Any) -> Post | None:
    """Convert a tweety Tweet to a normalized Post, or return None if filtered out."""
    raw_text = str(getattr(tweet, "text", "") or "")
    expanded_urls: list[str] = []

    for u in getattr(tweet, "urls", None) or []:
        short_url = getattr(u, "url", None)
        expanded = getattr(u, "expanded_url", None)
        if expanded:
            expanded_urls.append(str(expanded))
        if short_url and expanded:
            raw_text = raw_text.replace(str(short_url), str(expanded))

    for match in _URL_RE.findall(raw_text):
        expanded_urls.append(match)

    if any(_is_ignored_external_url(u) for u in expanded_urls):
        return None

    # Remove trailing t.co media links that X appends to tweet text
    media_list = getattr(tweet, "media", None) or []
    if media_list:
        raw_text = re.sub(r"\s*https://t\.co/[A-Za-z0-9]+\s*$", "", raw_text)

    author_obj = getattr(tweet, "author", None)
    username = str(getattr(author_obj, "username", "") or "")
    author_name = str(getattr(author_obj, "name", "") or username or "X")

    member_codes = extract_member_codes(raw_text)
    clean_text = strip_hashtags(raw_text)

    raw_tweet_id = str(getattr(tweet, "id", ""))
    edit_control = getattr(tweet, "edit_control", None)
    edit_ids = [str(x) for x in (getattr(edit_control, "tweet_ids", None) or []) if x]
    # Use the initial tweet ID when available so X edits don't bypass dedupe as a new ID
    canonical_id = edit_ids[0] if edit_ids else raw_tweet_id
    tweet_url = str(getattr(tweet, "url", "") or f"https://x.com/{username}/status/{raw_tweet_id}")
    created = getattr(tweet, "created_on", None) or getattr(tweet, "date", None)

    return Post(
        source=SOURCE_NAME,
        post_id=canonical_id,
        author=author_name,
        author_code=username.lower() or None,
        member_codes=member_codes,
        text=clean_text,
        url=tweet_url,
        published_at=_to_iso_timestamp(created),
        is_premium=False,
        media=_extract_media_items(tweet),
    )
