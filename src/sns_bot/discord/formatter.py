"""Format normalized posts into Discord message chunks respecting limits."""

from dataclasses import dataclass
from pathlib import Path

from sns_bot.models import Post

DISCORD_MAX_CONTENT = 2000
DISCORD_MAX_FILES_PER_MSG = 10
DISCORD_MAX_BATCH_BYTES = 8_500_000

_X_ACCOUNT_TAGS: dict[str, str] = {
    "we_nmixx": "#WE_NMIXX",
    "nmixx_official": "#NMIXX_OFFICIAL",
    "jypjapan_nmixx": "#NMIXX_JAPAN",
}

_IG_ACCOUNT_TAGS: dict[str, str] = {
    "nmixx_official": "#NMIXX_OFFICIAL",
    "jypjapan_nmixx": "#NMIXX_JAPAN",
}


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
) -> str:
    header_tokens: list[str] = []
    if ping_role_id:
        header_tokens.append(f"<@&{ping_role_id}>")
    if post.source == "x" and post.author_code:
        tag = _X_ACCOUNT_TAGS.get(post.author_code.lower(), f"#{post.author_code.upper()}")
        header_tokens.append(tag)
    elif post.source == "ig" and post.author_code:
        tag = _IG_ACCOUNT_TAGS.get(post.author_code.lower(), f"#{post.author_code.upper()}")
        header_tokens.append(tag)

    seen_member_roles: set[str] = {ping_role_id} if ping_role_id else set()
    for rid in [member_role_id, *(member_role_ids or [])]:
        if rid and rid not in seen_member_roles:
            seen_member_roles.add(rid)
            header_tokens.append(f"<@&{rid}>")
    role_tags = " ".join(header_tokens)
    parts: list[str] = []
    if role_tags:
        parts.append(role_tags)

    body = (
        translated_text.strip()
        if translated_text and translated_text.strip()
        else post.text.strip()
    )
    if post.is_premium:
        body = f"[Premium]\n{body}" if body else "[Premium]"

    ai_note = "-# (Dịch bởi AI)" if translated_text and translated_text.strip() else ""
    extra = "\n".join(fallback_links) if fallback_links else ""

    if not body and not extra:
        return role_tags[:DISCORD_MAX_CONTENT]

    suffix_parts = [p for p in (ai_note, extra) if p]
    suffix = "\n".join(suffix_parts)

    wrap_youtube_link = post.source == "youtube" and bool(post.url)
    wrap_code_block = not wrap_youtube_link
    link_overhead = (len(post.url) + 4) if wrap_youtube_link else 0
    fence_overhead = 8 if wrap_code_block else 0  # "```\n" + "\n```"

    overhead_parts = [p for p in (role_tags, suffix) if p]
    overhead = (
        sum(len(p) for p in overhead_parts)
        + (len(overhead_parts) * 2)
        + link_overhead
        + fence_overhead
    )
    available = max(0, DISCORD_MAX_CONTENT - overhead)

    if body:
        if wrap_youtube_link:
            body = body.replace("[", "\\[").replace("]", "\\]")
        else:
            body = body.replace("```", "'''")
        if len(body) > available:
            body = body[: max(0, available - 3)].rstrip() + "..."
            if wrap_youtube_link and body.endswith("\\..."):
                body = body[:-4] + "..."
        if wrap_youtube_link:
            body = f"[{body}]({post.url})"
        else:
            body = f"```\n{body}\n```"
        if ai_note:
            body = f"{body}\n{ai_note}"
        parts.append(body)
    elif wrap_youtube_link:
        masked = f"[{post.url}]({post.url})"
        parts.append(f"{masked}\n{ai_note}" if ai_note else masked)
    elif ai_note:
        parts.append(ai_note)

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
    main_content = _build_main_content(
        post,
        fallback_links,
        ping_role_id=ping_role_id,
        member_role_id=member_role_id,
        member_role_ids=member_role_ids,
        translated_text=translated_text,
    )
    batches = _batch_files(files)
    if not batches:
        return [DiscordChunk(content=main_content, files=[])]

    chunks: list[DiscordChunk] = [DiscordChunk(content=main_content, files=batches[0])]
    for batch in batches[1:]:
        chunks.append(DiscordChunk(content="", files=batch))
    return chunks
