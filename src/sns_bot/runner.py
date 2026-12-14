"""Pipeline orchestrator: baseline, dedupe, media prep, Discord delivery, and retries."""

import logging
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from sns_bot.config import Settings
from sns_bot.discord.client import DiscordClient
from sns_bot.discord.formatter import build_source_link_components, format_post_chunks
from sns_bot.media import prepare_media_for_post
from sns_bot.models import Post
from sns_bot.sources.base import SourceAdapter
from sns_bot.sources.fans.auth import FansAuthExpiredError
from sns_bot.storage.db import Database, utc_now_iso
from sns_bot.translator import translate_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunSummary:
    source: str
    fetched_count: int
    sent_count: int
    retried_count: int
    failed_count: int
    baseline_created: bool = False


def _allow_secondary_ping(source_name: str, settings: Settings) -> bool:
    if source_name == "youtube":
        return settings.youtube_ping_secondary_channels
    if source_name == "x":
        return settings.x_ping_secondary_channels
    if source_name == "ig":
        return settings.ig_ping_secondary_channels
    return settings.fans_ping_secondary_channels


def _resolve_ping_role_id(post: Post, settings: Settings) -> str | None:
    if post.source == "youtube":
        return settings.youtube_ping_role_id
    if post.source == "x":
        return settings.x_ping_role_id
    if post.source == "ig":
        return settings.ig_ping_role_id
    return settings.fans_ping_role_id


def _resolve_member_role_ids(post: Post, settings: Settings) -> list[str]:
    if post.member_codes:
        role_ids: list[str] = []
        for code in post.member_codes:
            rid = settings.fans_member_role_map.get(code.strip().lower())
            if rid and rid not in role_ids:
                role_ids.append(rid)
        return role_ids
    if post.source == "fans":
        key = (post.author_code or post.author).strip().lower()
        rid = settings.fans_member_role_map.get(key)
        return [rid] if rid else []
    return []


def deliver_post_to_channel(
    post: Post,
    channel_id: str,
    discord_client: DiscordClient,
    http_client: httpx.Client,
    settings: Settings,
    allow_ping: bool = True,
    is_secondary_thread: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Prepare media and send all message chunks for a single post to one channel."""
    ping_role_id = _resolve_ping_role_id(post, settings)
    with tempfile.TemporaryDirectory(prefix="sns_bot_") as tmp:
        prepared = prepare_media_for_post(post, Path(tmp), http_client, settings)
        translated = translate_text(
            post.text,
            settings.gemini_api_key,
            settings.gemini_model,
            settings.translate_target_lang,
            http_client,
        )
        chunks = format_post_chunks(
            post,
            prepared.files,
            prepared.fallback_links,
            ping_role_id=ping_role_id,
            member_role_ids=_resolve_member_role_ids(post, settings),
            translated_text=translated,
        )

        if dry_run:
            logger.info(
                "[DRY-RUN] Would send %s/%s to channel %s (%d msg(s), %d file(s), %d link(s))",
                post.source,
                post.post_id,
                channel_id,
                len(chunks),
                len(prepared.files),
                len(prepared.fallback_links),
            )
            return ["dry-run"]

        webhook_url = settings.webhook_url_for_source(post.source)
        thread_id = channel_id if (webhook_url and is_secondary_thread) else None
        components = build_source_link_components(post)
        sent_ids: list[str] = []
        for idx, chunk in enumerate(chunks):
            mentions = (
                {"roles": [ping_role_id]}
                if allow_ping and idx == 0 and ping_role_id
                else {"parse": [], "replied_user": False}
            )
            msg_id = discord_client.send_message(
                channel_id=channel_id,
                content=chunk.content,
                files=chunk.files,
                allowed_mentions=mentions,
                reply_to_message_id=sent_ids[0] if idx > 0 else None,
                components=components if idx == 0 else None,
                webhook_url=webhook_url,
                thread_id=thread_id,
            )
            sent_ids.append(msg_id)
        return sent_ids


def _forward_messages_to_channel(
    target_channel_id: str,
    source_channel_id: str,
    source_message_ids: list[str],
    discord_client: DiscordClient,
    dry_run: bool = False,
) -> list[str]:
    """Forward message IDs from primary channel to a secondary channel/thread."""
    if dry_run:
        logger.info(
            "[DRY-RUN] Would forward %d msg(s) from %s -> %s",
            len(source_message_ids),
            source_channel_id,
            target_channel_id,
        )
        return ["dry-run"]

    forwarded_ids: list[str] = []
    for mid in source_message_ids:
        fwd_id = discord_client.forward_message(
            target_channel_id=target_channel_id,
            source_channel_id=source_channel_id,
            source_message_id=mid,
        )
        forwarded_ids.append(fwd_id)
    return forwarded_ids


def run_source_cycle(
    source_adapter: SourceAdapter,
    db: Database,
    discord_client: DiscordClient,
    target_channel_ids: list[str],
    http_client: httpx.Client,
    settings: Settings,
    dry_run: bool = False,
) -> RunSummary:
    """Execute one full polling + delivery cycle for a source."""
    source_name = source_adapter.name
    started_at = utc_now_iso()
    fetched_count = 0
    sent_count = 0
    retried_count = 0
    failed_count = 0

    try:
        primary_channel_id = target_channel_ids[0] if target_channel_ids else None

        # 1. Process due retries first
        due_retries = db.get_due_retries(source_name, max_attempts=settings.retry_max_attempts)
        for item in due_retries:
            post = Post.model_validate_json(item.payload_json)
            if db.is_posted(source_name, post.post_id, item.target_channel_id):
                if not dry_run:
                    db.delete_retry(source_name, post.post_id, item.target_channel_id)
                continue
            try:
                primary_msg_ids = (
                    db.get_posted_message_ids(source_name, post.post_id, primary_channel_id)
                    if primary_channel_id
                    else []
                )
                use_forward = (
                    source_name == "fans"
                    and settings.fans_forward_secondary_channels
                    and primary_channel_id is not None
                    and item.target_channel_id != primary_channel_id
                    and bool(primary_msg_ids)
                )
                if use_forward:
                    assert primary_channel_id is not None
                    msg_ids = _forward_messages_to_channel(
                        item.target_channel_id,
                        primary_channel_id,
                        primary_msg_ids,
                        discord_client,
                        dry_run=dry_run,
                    )
                else:
                    allow_ping = item.target_channel_id == primary_channel_id or (
                        _allow_secondary_ping(source_name, settings)
                    )
                    msg_ids = deliver_post_to_channel(
                        post,
                        item.target_channel_id,
                        discord_client,
                        http_client,
                        settings,
                        allow_ping=allow_ping,
                        is_secondary_thread=(item.target_channel_id != primary_channel_id),
                        dry_run=dry_run,
                    )
                if not dry_run:
                    db.mark_posted(
                        source_name,
                        post.post_id,
                        item.target_channel_id,
                        post.published_at,
                        ",".join(msg_ids),
                    )
                    db.delete_retry(source_name, post.post_id, item.target_channel_id)
                retried_count += 1
            except Exception as exc:
                failed_count += 1
                logger.error(
                    "Retry failed for %s/%s -> %s: %s",
                    source_name,
                    post.post_id,
                    item.target_channel_id,
                    exc,
                )
                if not dry_run:
                    db.enqueue_retry(
                        source_name,
                        post.post_id,
                        item.target_channel_id,
                        item.payload_json,
                        str(exc),
                        base_delay_seconds=settings.retry_base_seconds,
                    )

        # 2. First-run baseline
        if not db.is_baseline_initialized(source_name):
            posts = source_adapter.fetch_posts(is_known_post=None)
            fetched_count = len(posts)
            if dry_run:
                logger.info(
                    "[DRY-RUN] Baseline not initialized; would mark %d post(s) as known.",
                    fetched_count,
                )
                return RunSummary(
                    source=source_name,
                    fetched_count=fetched_count,
                    sent_count=0,
                    retried_count=retried_count,
                    failed_count=failed_count,
                    baseline_created=False,
                )

            for post in posts:
                for cid in target_channel_ids:
                    db.mark_posted(source_name, post.post_id, cid, post.published_at, None)
            db.mark_baseline_initialized(source_name)
            db.log_run(started_at, utc_now_iso(), source_name, fetched_count, 0, None)
            logger.info("Initialized baseline for %s with %d post(s)", source_name, fetched_count)
            return RunSummary(
                source=source_name,
                fetched_count=fetched_count,
                sent_count=0,
                retried_count=retried_count,
                failed_count=failed_count,
                baseline_created=True,
            )

        # 3. Normal polling with catch-up
        posts = source_adapter.fetch_posts(
            is_known_post=lambda pid: db.any_posted_for_source(source_name, pid),
        )
        fetched_count = len(posts)

        # Order oldest -> newest so Discord preserves chronological order
        posts_chrono = sorted(posts, key=lambda p: p.published_at)

        for post in posts_chrono:
            # Skip posts already baselined/sent for this source (e.g. after channel changes);
            # partial per-channel failures are handled via retry_queue in step 1.
            if db.any_posted_for_source(source_name, post.post_id):
                continue
            pending_targets = [
                cid
                for cid in target_channel_ids
                if not db.is_posted(source_name, post.post_id, cid)
            ]
            if not pending_targets:
                continue

            primary_msg_ids = (
                db.get_posted_message_ids(source_name, post.post_id, primary_channel_id)
                if primary_channel_id
                else []
            )

            # Send to primary channel first (if pending)
            if primary_channel_id and primary_channel_id in pending_targets:
                if dry_run:
                    deliver_post_to_channel(
                        post,
                        primary_channel_id,
                        discord_client,
                        http_client,
                        settings,
                        dry_run=True,
                    )
                    primary_msg_ids = ["dry-run"]
                    sent_count += 1
                else:
                    try:
                        primary_msg_ids = deliver_post_to_channel(
                            post,
                            primary_channel_id,
                            discord_client,
                            http_client,
                            settings,
                            dry_run=False,
                        )
                        db.mark_posted(
                            source_name,
                            post.post_id,
                            primary_channel_id,
                            post.published_at,
                            ",".join(primary_msg_ids),
                        )
                        sent_count += 1
                        logger.info(
                            "Sent %s/%s (%s) -> channel %s (msgs=%s)",
                            source_name,
                            post.post_id,
                            post.author,
                            primary_channel_id,
                            ",".join(primary_msg_ids),
                        )
                    except Exception as exc:
                        failed_count += 1
                        logger.error(
                            "Failed sending %s/%s -> channel %s: %s",
                            source_name,
                            post.post_id,
                            primary_channel_id,
                            exc,
                        )
                        db.enqueue_retry(
                            source_name,
                            post.post_id,
                            primary_channel_id,
                            post.model_dump_json(),
                            str(exc),
                            base_delay_seconds=settings.retry_base_seconds,
                        )

            # Deliver to secondary channels (forward when primary succeeded, else direct/retry)
            for cid in pending_targets:
                if cid == primary_channel_id:
                    continue
                use_forward = (
                    source_name == "fans"
                    and settings.fans_forward_secondary_channels
                    and primary_channel_id is not None
                    and bool(primary_msg_ids)
                )
                if dry_run:
                    if use_forward:
                        assert primary_channel_id is not None
                        _forward_messages_to_channel(
                            cid, primary_channel_id, primary_msg_ids, discord_client, dry_run=True
                        )
                    else:
                        deliver_post_to_channel(
                            post,
                            cid,
                            discord_client,
                            http_client,
                            settings,
                            allow_ping=_allow_secondary_ping(source_name, settings),
                            is_secondary_thread=True,
                            dry_run=True,
                        )
                    sent_count += 1
                    continue

                try:
                    if use_forward:
                        assert primary_channel_id is not None
                        msg_ids = _forward_messages_to_channel(
                            cid, primary_channel_id, primary_msg_ids, discord_client, dry_run=False
                        )
                        action = "Forwarded"
                    else:
                        msg_ids = deliver_post_to_channel(
                            post,
                            cid,
                            discord_client,
                            http_client,
                            settings,
                            allow_ping=_allow_secondary_ping(source_name, settings),
                            is_secondary_thread=True,
                            dry_run=False,
                        )
                        action = "Sent"
                    db.mark_posted(
                        source_name,
                        post.post_id,
                        cid,
                        post.published_at,
                        ",".join(msg_ids),
                    )
                    sent_count += 1
                    logger.info(
                        "%s %s/%s (%s) -> channel %s (msgs=%s)",
                        action,
                        source_name,
                        post.post_id,
                        post.author,
                        cid,
                        ",".join(msg_ids),
                    )
                except Exception as exc:
                    failed_count += 1
                    logger.error(
                        "Failed sending %s/%s -> channel %s: %s",
                        source_name,
                        post.post_id,
                        cid,
                        exc,
                    )
                    db.enqueue_retry(
                        source_name,
                        post.post_id,
                        cid,
                        post.model_dump_json(),
                        str(exc),
                        base_delay_seconds=settings.retry_base_seconds,
                    )

        if not dry_run:
            db.record_run_success(source_name)
            db.log_run(started_at, utc_now_iso(), source_name, fetched_count, sent_count, None)

        return RunSummary(
            source=source_name,
            fetched_count=fetched_count,
            sent_count=sent_count,
            retried_count=retried_count,
            failed_count=failed_count,
        )

    except FansAuthExpiredError as exc:
        if not dry_run:
            db.record_run_failure(source_name)
            db.log_run(started_at, utc_now_iso(), source_name, fetched_count, sent_count, str(exc))
        raise
    except Exception as exc:
        if not dry_run:
            failures = db.record_run_failure(source_name)
            db.log_run(started_at, utc_now_iso(), source_name, fetched_count, sent_count, str(exc))
            logger.error(
                "Run failed for %s (consecutive_failures=%d): %s", source_name, failures, exc
            )
        raise
