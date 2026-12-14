"""Format normalized posts into Discord message chunks respecting limits."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sns_bot.models import Post

DISCORD_MAX_CONTENT = 2000
DISCORD_MAX_FILES_PER_MSG = 10
DISCORD_MAX_BATCH_BYTES = 8_500_000

_SOURCE_BUTTON_LABELS: dict[str, str] = {
    "fans": "Xem trên FANS",
    "youtube": "Xem trên YouTube",
    "x": "Xem trên X",
    "ig": "Xem trên Instagram",
}


def build_source_link_components(post: Post) -> list[dict[str, Any]] | None:
    """Build a Discord Action Row with a Link Button pointing to the original post."""
    if not post.url or not post.url.startswith(("http://", "https://")):
        return None
    label = _SOURCE_BUTTON_LABELS.get(post.source, f"Xem trên {post.source.upper()}")
    return [
        {
            "type": 1,
            "components": [
                {
                    "type": 2,
                    "style": 5,
                    "label": label,
                    "url": post.url,
                }
            ],
        }
    ]


@dataclass(frozen=True)
class DiscordChunk:
    content: str
    files: list[Path]


def _build_main_content(
    post: Post,
    fallback_links: list[str],
    ping_role_id: str | None = None,
    member_role_id: str | None = None,
    member_role_ids: list[str] | None = None,
    translated_text: str | None = None,
    has_attachments: bool = False,
) -> str:
    header_tokens: list[str] = []
    if ping_role_id:
        header_tokens.append(f"<@&{ping_role_id}>")

    seen_member_roles: set[str] = {ping_role_id} if ping_role_id else set()
    for rid in [member_role_id, *(member_role_ids or [])]:
        if rid and rid not in seen_member_roles:
            seen_member_roles.add(rid)
            header_tokens.append(f"<@&{rid}>")
    role_tags = " ".join(header_tokens)
    parts: list[str] = []
    if role_tags:
        parts.append(role_tags)

    raw_body = (
        translated_text
        if translated_text and translated_text.strip()
        else post.text
    )
    body = raw_body.strip(" \t\r\n\u2800\u3164\u200b\ufeff")
    if post.is_premium:
        body = f"[Premium]\n{body}" if body else "[Premium]"

    extra = "\n".join(fallback_links) if fallback_links else ""

    if not body and not extra:
        return role_tags[:DISCORD_MAX_CONTENT]

    wrap_youtube_link = post.source == "youtube" and bool(post.url)
    link_overhead = (len(post.url) + 4) if wrap_youtube_link else 0

    overhead_parts = [p for p in (role_tags, extra) if p]
    overhead = sum(len(p) for p in overhead_parts) + (len(overhead_parts) * 2) + link_overhead
    available = max(0, DISCORD_MAX_CONTENT - overhead)

    if body:
        if wrap_youtube_link:
            body = body.replace("[", "\\[").replace("]", "\\]")
        if len(body) > available:
            body = body[: max(0, available - 3)].rstrip() + "..."
            if wrap_youtube_link and body.endswith("\\..."):
                body = body[:-4] + "..."
        if wrap_youtube_link:
            body = f"[{body}]({post.url})"
        parts.append(body)
    elif wrap_youtube_link:
        parts.append(f"[{post.url}]({post.url})")

    if extra:
        parts.append(extra)

    return "\n\n".join(parts)[:DISCORD_MAX_CONTENT]


def _batch_files(files: list[Path]) -> list[list[Path]]:
    if not files:
        return []
    batches: list[list[Path]] = []
    current_batch: list[Path] = []
    current_bytes = 0

    for path in files:
        size = path.stat().st_size if path.exists() else 0
        exceeds_count = len(current_batch) >= DISCORD_MAX_FILES_PER_MSG
        exceeds_bytes = current_batch and (current_bytes + size > DISCORD_MAX_BATCH_BYTES)
        if exceeds_count or exceeds_bytes:
            batches.append(current_batch)
            current_batch = []
            current_bytes = 0
        current_batch.append(path)
        current_bytes += size

    if current_batch:
        batches.append(current_batch)
    return batches


def format_post_chunks(
    post: Post,
    files: list[Path],
    fallback_links: list[str],
    ping_role_id: str | None = None,
    member_role_id: str | None = None,
    member_role_ids: list[str] | None = None,
    translated_text: str | None = None,
) -> list[DiscordChunk]:
    """Split a post and its attachments into Discord-safe message chunks."""
    batches = _batch_files(files)
    main_content = _build_main_content(
        post,
        fallback_links,
        ping_role_id=ping_role_id,
        member_role_id=member_role_id,
        member_role_ids=member_role_ids,
        translated_text=translated_text,
        has_attachments=bool(batches),
    )
    if not batches:
        return [DiscordChunk(content=main_content, files=[])]

    chunks: list[DiscordChunk] = [DiscordChunk(content=main_content, files=batches[0])]
    for batch in batches[1:]:
        chunks.append(DiscordChunk(content="", files=batch))
    return chunks
