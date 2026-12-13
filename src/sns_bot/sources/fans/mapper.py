"""Map raw FANS GraphQL post objects into the shared Post model."""

from typing import Any

from sns_bot.models import MediaItem, MediaType, Post


def _extract_text(raw: dict[str, Any]) -> str:
    body = (raw.get("body") or "").strip()
    if body:
        return body

    blocks = raw.get("bodyBlocks") or []
    parts: list[str] = []
    for block in blocks:
        if block.get("category") == "TEXT":
            content = ((block.get("text") or {}).get("content") or "").strip()
            if content:
                parts.append(content)
    return "\n".join(parts)


def _map_attachment(att: dict[str, Any]) -> MediaItem | None:
    typename = att.get("__typename")
    key = att.get("key") or ""
    filename_hint = key.split("/")[-1] if key else None

    if typename == "Image":
        return MediaItem(
            media_type=MediaType.IMAGE,
            url=att.get("url"),
            thumbnail_url=att.get("thumbnailUrl"),
            mime=att.get("mime"),
            filename_hint=filename_hint,
        )
    if typename == "Video":
        return MediaItem(
            media_type=MediaType.VIDEO,
            url=att.get("url"),
            thumbnail_url=att.get("thumbnailUrl"),
            hls_url=att.get("m3u8Url"),
            mime=att.get("mime"),
            duration=att.get("duration"),
            filename_hint=filename_hint,
        )
    if typename == "Audio":
        return MediaItem(
            media_type=MediaType.AUDIO,
            url=att.get("url"),
            mime=att.get("mime"),
            duration=att.get("duration"),
            filename_hint=filename_hint,
        )
    return None


def map_fans_post(raw: dict[str, Any], group_code: str = "nmixx") -> Post:
    """Convert a FANS GraphQL Post dict into a normalized Post."""
    member = raw.get("member") or {}
    author = member.get("nickname") or group_code.upper()
    artist_code = ((member.get("artist") or {}).get("code") or "").strip().lower() or None
    slug = raw.get("slug") or ""
    url = f"https://app.fans/community/{group_code}/post/{slug}" if slug else "https://app.fans"
    is_premium = raw.get("premium") is not None

    media: list[MediaItem] = []
    if not is_premium:
        for att in raw.get("attachments") or []:
            mapped = _map_attachment(att)
            if mapped is not None:
                media.append(mapped)

    return Post(
        source="fans",
        post_id=str(raw["id"]),
        author=author,
        author_code=artist_code,
        text=_extract_text(raw),
        url=url,
        published_at=raw["firstActivatedAt"],
        is_premium=is_premium,
        media=media,
    )
