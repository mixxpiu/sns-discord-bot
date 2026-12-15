"""Map instagrapi Media objects to normalized Post models (feed posts only, no reels)."""

from datetime import UTC, datetime
from typing import Any

from sns_bot.models import MediaItem, MediaType, Post
from sns_bot.sources.text_utils import extract_member_codes, strip_trailing_hashtags

SOURCE_NAME = "ig"


def _to_iso_timestamp(value: Any) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=UTC)
        return dt.astimezone(UTC).isoformat()
    if value:
        return str(value)
    return datetime.now(UTC).isoformat()


def _extract_media_items(media: Any) -> list[MediaItem]:
    items: list[MediaItem] = []
    media_type = int(getattr(media, "media_type", 0) or 0)

    if media_type == 8:  # carousel_container
        for res in getattr(media, "resources", None) or []:
            res_type = int(getattr(res, "media_type", 0) or 0)
            thumb = getattr(res, "thumbnail_url", None)
            video_url = getattr(res, "video_url", None)
            if res_type == 2 and video_url:
                items.append(
                    MediaItem(
                        media_type=MediaType.VIDEO,
                        url=str(video_url),
                        thumbnail_url=str(thumb) if thumb else None,
                        mime="video/mp4",
                    )
                )
            elif thumb:
                items.append(
                    MediaItem(
                        media_type=MediaType.IMAGE,
                        url=str(thumb),
                        thumbnail_url=str(thumb),
                    )
                )
        return items

    thumb = getattr(media, "thumbnail_url", None)
    video_url = getattr(media, "video_url", None)
    if media_type == 2 and video_url:
        items.append(
            MediaItem(
                media_type=MediaType.VIDEO,
                url=str(video_url),
                thumbnail_url=str(thumb) if thumb else None,
                mime="video/mp4",
            )
        )
    elif thumb:
        items.append(
            MediaItem(
                media_type=MediaType.IMAGE,
                url=str(thumb),
                thumbnail_url=str(thumb),
            )
        )
    return items


def ig_media_to_post(media: Any, fallback_username: str = "") -> Post | None:
    """Convert an instagrapi Media object to a normalized Post, or None if it is a Reel."""
    product_type = str(getattr(media, "product_type", "") or "").lower()
    if product_type == "clips":
        return None

    user_obj = getattr(media, "user", None)
    username = str(getattr(user_obj, "username", "") or fallback_username or "")
    author_name = str(getattr(user_obj, "full_name", "") or username or "Instagram")

    raw_caption = str(getattr(media, "caption_text", "") or "")
    member_codes = extract_member_codes(raw_caption)
    clean_text = strip_trailing_hashtags(raw_caption)

    post_id = str(getattr(media, "pk", ""))
    code = str(getattr(media, "code", "") or "")
    post_url = f"https://www.instagram.com/p/{code}/" if code else "https://www.instagram.com/"
    taken_at = getattr(media, "taken_at", None)

    return Post(
        source=SOURCE_NAME,
        post_id=post_id,
        author=author_name,
        author_code=username.lower() or None,
        member_codes=member_codes,
        text=clean_text,
        url=post_url,
        published_at=_to_iso_timestamp(taken_at),
        is_premium=False,
        media=_extract_media_items(media),
    )
