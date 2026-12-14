"""YouTube WebSub listener (ytnoti) and delivery handler."""

import asyncio
import logging
import threading

import httpx
from ytnoti import Video, YouTubeNotifier

from sns_bot.config import Settings
from sns_bot.discord.client import DiscordClient
from sns_bot.models import Post
from sns_bot.runner import deliver_post_to_channel
from sns_bot.sources.youtube.metadata import (
    SOURCE_NAME,
    YouTubeVideoKind,
    inspect_youtube_video,
    to_post,
)
from sns_bot.storage.db import Database

logger = logging.getLogger(__name__)
_EVENT_LOCK = threading.Lock()


def process_youtube_video_event(
    video_id: str,
    settings: Settings,
    http_client: httpx.Client,
    discord_client: DiscordClient,
    db: Database,
    *,
    fallback_title: str = "",
    fallback_channel_name: str = "",
    fallback_channel_id: str = "",
    fallback_published_at: str = "",
    dry_run: bool = False,
) -> str:
    """Inspect a YouTube video ID and deliver it to Discord if eligible."""
    target_channel_ids = settings.youtube_target_channel_ids
    if not target_channel_ids:
        logger.warning("YOUTUBE_TARGET_CHANNELS is empty; skipping video %s", video_id)
        return "no_targets"

    with _EVENT_LOCK:
        pending_targets = [
            cid for cid in target_channel_ids if not db.is_posted(SOURCE_NAME, video_id, cid)
        ]
        if not pending_targets:
            logger.debug("YouTube video %s already posted to all targets; ignoring", video_id)
            return "already_posted"

        info = inspect_youtube_video(
            video_id=video_id,
            http_client=http_client,
            fallback_title=fallback_title,
            fallback_channel_name=fallback_channel_name,
            fallback_channel_id=fallback_channel_id,
            fallback_published_at=fallback_published_at,
        )

        if info.kind == YouTubeVideoKind.UPCOMING:
            if not dry_run:
                db.upsert_youtube_upcoming(video_id, info.channel_id, info.title)
            logger.info(
                "YouTube stream %s (%s) is UPCOMING; waiting until live",
                video_id,
                info.title,
            )
            return "upcoming_skipped"

        if not dry_run:
            db.remove_youtube_upcoming(video_id)

        post = to_post(info)
        primary_channel_id = target_channel_ids[0]
        sent_any = False

        for cid in pending_targets:
            allow_ping = (cid == primary_channel_id) or settings.youtube_ping_secondary_channels
            try:
                msg_ids = deliver_post_to_channel(
                    post=post,
                    channel_id=cid,
                    discord_client=discord_client,
                    http_client=http_client,
                    settings=settings,
                    allow_ping=allow_ping,
                    is_secondary_thread=(cid != primary_channel_id),
                    dry_run=dry_run,
                )
                if not dry_run:
                    db.mark_posted(
                        SOURCE_NAME,
                        post.post_id,
                        cid,
                        post.published_at,
                        ",".join(msg_ids),
                    )
                sent_any = True
                logger.info(
                    "Sent youtube/%s [%s] (%s) -> channel %s (msgs=%s)",
                    post.post_id,
                    info.kind.value,
                    post.author,
                    cid,
                    ",".join(msg_ids),
                )
            except Exception as exc:
                logger.error("Failed sending youtube/%s -> channel %s: %s", video_id, cid, exc)
                if not dry_run:
                    db.enqueue_retry(
                        SOURCE_NAME,
                        post.post_id,
                        cid,
                        post.model_dump_json(),
                        str(exc),
                        base_delay_seconds=settings.retry_base_seconds,
                    )

        return "sent" if sent_any else "failed"


def check_pending_upcoming_and_retries(
    settings: Settings,
    http_client: httpx.Client,
    discord_client: DiscordClient,
    db: Database,
    dry_run: bool = False,
) -> tuple[int, int]:
    """Re-check upcoming YouTube streams for live start and process due YouTube retries."""
    sent_live = 0
    for video_id, channel_id, title in db.list_youtube_upcoming():
        try:
            status = process_youtube_video_event(
                video_id=video_id,
                settings=settings,
                http_client=http_client,
                discord_client=discord_client,
                db=db,
                fallback_title=title,
                fallback_channel_id=channel_id,
                dry_run=dry_run,
            )
            if status == "sent":
                sent_live += 1
        except Exception as exc:
            logger.warning("Failed checking upcoming YouTube video %s: %s", video_id, exc)

    retried = 0
    target_ids = settings.youtube_target_channel_ids
    primary_channel_id = target_ids[0] if target_ids else None
    with _EVENT_LOCK:
        due = db.get_due_retries(SOURCE_NAME, max_attempts=settings.retry_max_attempts)
        for item in due:
            post = Post.model_validate_json(item.payload_json)
            if db.is_posted(SOURCE_NAME, post.post_id, item.target_channel_id):
                if not dry_run:
                    db.delete_retry(SOURCE_NAME, post.post_id, item.target_channel_id)
                continue
            allow_ping = (
                item.target_channel_id == primary_channel_id
                or settings.youtube_ping_secondary_channels
            )
            try:
                msg_ids = deliver_post_to_channel(
                    post=post,
                    channel_id=item.target_channel_id,
                    discord_client=discord_client,
                    http_client=http_client,
                    settings=settings,
                    allow_ping=allow_ping,
                    is_secondary_thread=(item.target_channel_id != primary_channel_id),
                    dry_run=dry_run,
                )
                if not dry_run:
                    db.mark_posted(
                        SOURCE_NAME,
                        post.post_id,
                        item.target_channel_id,
                        post.published_at,
                        ",".join(msg_ids),
                    )
                    db.delete_retry(SOURCE_NAME, post.post_id, item.target_channel_id)
                retried += 1
            except Exception as exc:
                logger.error(
                    "Retry failed for youtube/%s -> %s: %s",
                    post.post_id,
                    item.target_channel_id,
                    exc,
                )
                if not dry_run:
                    db.enqueue_retry(
                        SOURCE_NAME,
                        post.post_id,
                        item.target_channel_id,
                        item.payload_json,
                        str(exc),
                        base_delay_seconds=settings.retry_base_seconds,
                    )

    return sent_live, retried


def _handle_ytnoti_video_sync(video: Video, settings: Settings, dry_run: bool = False) -> None:
    db = Database(settings.db_path)
    try:
        with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
            discord_client = DiscordClient(
                bot_token=settings.discord_bot_token,
                http_client=http_client,
            )
            published_at = str(video.timestamp.published) if video.timestamp else ""
            process_youtube_video_event(
                video_id=video.id,
                settings=settings,
                http_client=http_client,
                discord_client=discord_client,
                db=db,
                fallback_title=video.title,
                fallback_channel_name=video.channel.name,
                fallback_channel_id=video.channel.id,
                fallback_published_at=published_at,
                dry_run=dry_run,
            )
    except Exception:
        logger.exception("Unhandled error processing ytnoti event for video %s", video.id)
    finally:
        db.close()


def build_youtube_notifier(settings: Settings, dry_run: bool = False) -> YouTubeNotifier:
    """Create and configure a YouTubeNotifier subscribed to tracked channels."""
    notifier = YouTubeNotifier(
        callback_url=settings.youtube_callback_url,
        password=settings.youtube_webhook_secret,
    )
    channel_ids = settings.youtube_tracked_channel_ids
    if not channel_ids:
        raise ValueError("YOUTUBE_CHANNEL_IDS must contain at least one channel ID")

    notifier.subscribe(channel_ids)

    @notifier.upload()
    async def _on_upload(video: Video) -> None:
        logger.info("ytnoti upload event: %s (%s)", video.id, video.title)
        await asyncio.to_thread(_handle_ytnoti_video_sync, video, settings, dry_run)

    @notifier.edit()
    async def _on_edit(video: Video) -> None:
        # Already-posted videos are skipped inside process_youtube_video_event;
        # upcoming -> live transitions are caught here immediately.
        logger.debug("ytnoti edit event: %s (%s)", video.id, video.title)
        await asyncio.to_thread(_handle_ytnoti_video_sync, video, settings, dry_run)

    return notifier
