"""CLI entry point for sns-discord-bot."""

import argparse
import contextlib
import json
import logging
import random
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from sns_bot.config import Settings
from sns_bot.discord.client import DiscordClient
from sns_bot.logging_config import setup_logging
from sns_bot.runner import run_source_cycle
from sns_bot.sources.fans.auth import SOURCE_NAME as FANS_SOURCE
from sns_bot.sources.fans.auth import FansAuthExpiredError, FansAuthManager
from sns_bot.sources.fans.client import FansClient
from sns_bot.sources.ig.client import IGAuthError, IGClient
from sns_bot.sources.ig.mapper import SOURCE_NAME as IG_SOURCE
from sns_bot.sources.x.client import XAuthError, XClient
from sns_bot.sources.x.mapper import SOURCE_NAME as X_SOURCE
from sns_bot.sources.youtube.notifier import (
    build_youtube_notifier,
    check_pending_upcoming_and_retries,
    process_youtube_video_event,
)
from sns_bot.storage.db import Database

logger = logging.getLogger(__name__)


def _cmd_bootstrap_fans(args: argparse.Namespace, settings: Settings, db: Database) -> int:
    auth = FansAuthManager(db, settings)
    access_token = args.access_token
    refresh_token = args.refresh_token
    client_uuid = args.client_uuid

    if not access_token and args.file:
        path = Path(args.file)
        if not path.exists():
            print(f"Bootstrap file not found: {path}", file=sys.stderr)
            return 1
        data = json.loads(path.read_text(encoding="utf-8"))
        access_token = data.get("accessToken")
        refresh_token = data.get("refreshToken")
        client_uuid = data.get("clientUuid")

    if not access_token or not client_uuid:
        print("accessToken and clientUuid are required.", file=sys.stderr)
        return 1

    session = auth.bootstrap(
        access_token=access_token,
        refresh_token=refresh_token,
        client_uuid=client_uuid,
    )
    print(f"FANS session saved (status={session.status}, expires_at={session.expires_at})")
    return 0


def _cmd_status(settings: Settings, db: Database) -> int:
    session = db.get_auth_session(FANS_SOURCE)
    baseline = db.is_baseline_initialized(FANS_SOURCE)
    due = db.get_due_retries(FANS_SOURCE, max_attempts=settings.retry_max_attempts)
    print(f"Target channels : {settings.fans_target_channel_ids}")
    print(f"Baseline ready  : {baseline}")
    if session:
        print(f"FANS auth status: {session.status} (expires_at={session.expires_at})")
    else:
        print("FANS auth status: NOT BOOTSTRAPPED")
    print(f"Due retries     : {len(due)}")
    if settings.x_resolved_list_id:
        x_baseline = db.is_baseline_initialized(X_SOURCE)
        x_due = db.get_due_retries(X_SOURCE, max_attempts=settings.retry_max_attempts)
        print(f"X list ID       : {settings.x_resolved_list_id}")
        print(f"X baseline ready: {x_baseline}")
        print(f"X due retries   : {len(x_due)}")
    if settings.ig_tracked_usernames:
        ig_baseline = db.is_baseline_initialized(IG_SOURCE)
        ig_due = db.get_due_retries(IG_SOURCE, max_attempts=settings.retry_max_attempts)
        print(f"IG usernames    : {settings.ig_tracked_usernames}")
        print(f"IG baseline ready: {ig_baseline}")
        print(f"IG due retries  : {len(ig_due)}")
    return 0


def _is_x_enabled(settings: Settings) -> bool:
    has_auth = (
        bool(settings.x_auth_token)
        or settings.x_session_path.with_suffix(".tw_session").exists()
    )
    return bool(settings.x_target_channel_ids and settings.x_resolved_list_id and has_auth)


def _is_ig_enabled(settings: Settings) -> bool:
    has_auth = bool(settings.ig_session_id) or settings.ig_session_path.exists()
    return bool(settings.ig_target_channel_ids and settings.ig_tracked_usernames and has_auth)


def _run_fans_once(settings: Settings, db: Database, dry_run: bool) -> int:
    auth = FansAuthManager(db, settings)
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        fans_client = FansClient(settings=settings, auth_manager=auth, http_client=http_client)
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token, http_client=http_client
        )
        try:
            summary = run_source_cycle(
                source_adapter=fans_client,
                db=db,
                discord_client=discord_client,
                target_channel_ids=settings.fans_target_channel_ids,
                http_client=http_client,
                settings=settings,
                dry_run=dry_run,
            )
            logger.info(
                "Cycle finished: source=%s fetched=%d sent=%d retried=%d "
                "failed=%d baseline_created=%s",
                summary.source,
                summary.fetched_count,
                summary.sent_count,
                summary.retried_count,
                summary.failed_count,
                summary.baseline_created,
            )
            return 0
        except FansAuthExpiredError as exc:
            logger.critical("Halted: %s", exc)
            return 2


def _run_x_once(settings: Settings, db: Database, dry_run: bool) -> int:
    if not _is_x_enabled(settings):
        logger.warning("X source is not configured; skipping X cycle")
        return 0
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        x_client = XClient(settings=settings)
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token, http_client=http_client
        )
        try:
            summary = run_source_cycle(
                source_adapter=x_client,
                db=db,
                discord_client=discord_client,
                target_channel_ids=settings.x_target_channel_ids,
                http_client=http_client,
                settings=settings,
                dry_run=dry_run,
            )
            logger.info(
                "Cycle finished: source=%s fetched=%d sent=%d retried=%d "
                "failed=%d baseline_created=%s",
                summary.source,
                summary.fetched_count,
                summary.sent_count,
                summary.retried_count,
                summary.failed_count,
                summary.baseline_created,
            )
            return 0
        except XAuthError as exc:
            logger.critical("X auth error: %s", exc)
            return 2


def _run_ig_once(settings: Settings, db: Database, dry_run: bool) -> int:
    if not _is_ig_enabled(settings):
        logger.warning("IG source is not configured; skipping IG cycle")
        return 0
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        ig_client = IGClient(settings=settings)
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token, http_client=http_client
        )
        try:
            summary = run_source_cycle(
                source_adapter=ig_client,
                db=db,
                discord_client=discord_client,
                target_channel_ids=settings.ig_target_channel_ids,
                http_client=http_client,
                settings=settings,
                dry_run=dry_run,
            )
            logger.info(
                "Cycle finished: source=%s fetched=%d sent=%d retried=%d "
                "failed=%d baseline_created=%s",
                summary.source,
                summary.fetched_count,
                summary.sent_count,
                summary.retried_count,
                summary.failed_count,
                summary.baseline_created,
            )
            return 0
        except IGAuthError as exc:
            logger.critical("IG auth error: %s", exc)
            return 2


def _cmd_run(args: argparse.Namespace, settings: Settings, db: Database) -> int:
    source = getattr(args, "source", "all")
    rc = 0
    if source in ("all", "fans"):
        rc = max(rc, _run_fans_once(settings, db, args.dry_run))
    if source in ("all", "x") and (source == "x" or _is_x_enabled(settings)):
        rc = max(rc, _run_x_once(settings, db, args.dry_run))
    if source in ("all", "ig") and (source == "ig" or _is_ig_enabled(settings)):
        rc = max(rc, _run_ig_once(settings, db, args.dry_run))
    return rc


def _next_x_delay(base_interval: int, jitter: int) -> float:
    """Compute next X poll delay with random symmetric jitter (minimum 60s)."""
    base = max(60, base_interval)
    j = max(0, jitter)
    low = max(60.0, float(base - j))
    high = float(base + j)
    return random.uniform(low, high)


def _is_quiet_hours(
    settings: Settings, now_dt: datetime | None = None
) -> tuple[bool, float]:
    """Return (in_quiet_hours, seconds_until_quiet_ends) in configured timezone."""
    start = settings.quiet_hours_start
    end = settings.quiet_hours_end
    if start is None or end is None or start == end:
        return False, 0.0

    tz = ZoneInfo(settings.quiet_hours_timezone)
    local_now = now_dt.astimezone(tz) if now_dt else datetime.now(tz)
    hour = local_now.hour

    if start < end:
        in_quiet = start <= hour < end
    else:
        in_quiet = hour >= start or hour < end

    if not in_quiet:
        return False, 0.0

    wake = local_now.replace(hour=end, minute=0, second=0, microsecond=0)
    if wake <= local_now:
        wake += timedelta(days=1)
    return True, max(1.0, (wake - local_now).total_seconds())


def _cmd_start(args: argparse.Namespace, settings: Settings, db: Database) -> int:
    interval = max(10, args.interval or settings.poll_interval_seconds)
    yt_check_interval = max(15, settings.youtube_upcoming_check_seconds)
    stop_event = threading.Event()

    def _handle_stop(signum: int, _frame: object) -> None:
        logger.info("Received signal %d, shutting down...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_stop)

    yt_enabled = bool(
        settings.youtube_target_channel_ids
        and settings.youtube_tracked_channel_ids
        and settings.youtube_callback_url
    )

    with contextlib.ExitStack() as stack:
        if yt_enabled:
            notifier = build_youtube_notifier(settings, dry_run=args.dry_run)
            stack.enter_context(
                notifier.run_in_background(
                    host=settings.youtube_webhook_host,
                    port=settings.youtube_webhook_port,
                )
            )
            logger.info(
                "YouTube ytnoti listener started on %s:%d (callback=%s, channels=%d)",
                settings.youtube_webhook_host,
                settings.youtube_webhook_port,
                settings.youtube_callback_url,
                len(settings.youtube_tracked_channel_ids),
            )

        logger.info("Starting sns-bot scheduler (fans_interval=%ds)", interval)
        x_interval = max(60, settings.x_poll_interval_seconds)
        x_jitter = max(0, settings.x_poll_jitter_seconds)
        x_enabled = _is_x_enabled(settings)
        if x_enabled:
            logger.info(
                "X polling enabled (interval=%ds +/- %ds, list_id=%s)",
                x_interval,
                x_jitter,
                settings.x_resolved_list_id,
            )

        ig_interval = max(60, settings.ig_poll_interval_seconds)
        ig_jitter = max(0, settings.ig_poll_jitter_seconds)
        ig_enabled = _is_ig_enabled(settings)
        if ig_enabled:
            logger.info(
                "IG polling enabled (interval=%ds +/- %ds, accounts=%s)",
                ig_interval,
                ig_jitter,
                settings.ig_tracked_usernames,
            )

        next_fans_at = 0.0
        next_x_at = 0.0
        next_ig_at = 0.0
        next_yt_check_at = 0.0

        while not stop_event.is_set():
            in_quiet, sleep_until_wake = _is_quiet_hours(settings)
            if in_quiet:
                logger.info(
                    "Quiet hours active (%02d:00-%02d:00 %s); pausing polling for %.0fs",
                    settings.quiet_hours_start,
                    settings.quiet_hours_end,
                    settings.quiet_hours_timezone,
                    sleep_until_wake,
                )
                stop_event.wait(timeout=sleep_until_wake)
                continue

            now = time.monotonic()
            if now >= next_fans_at:
                try:
                    _run_fans_once(settings, db, args.dry_run)
                except Exception as exc:
                    logger.error("Unhandled error in scheduled FANS cycle: %s", exc)
                next_fans_at = time.monotonic() + interval

            if x_enabled and now >= next_x_at:
                try:
                    _run_x_once(settings, db, args.dry_run)
                except Exception as exc:
                    logger.error("Unhandled error in scheduled X cycle: %s", exc)
                delay = _next_x_delay(x_interval, x_jitter)
                logger.debug("Next X poll scheduled in %.1fs", delay)
                next_x_at = time.monotonic() + delay

            if ig_enabled and now >= next_ig_at:
                try:
                    _run_ig_once(settings, db, args.dry_run)
                except Exception as exc:
                    logger.error("Unhandled error in scheduled IG cycle: %s", exc)
                ig_delay = _next_x_delay(ig_interval, ig_jitter)
                logger.debug("Next IG poll scheduled in %.1fs", ig_delay)
                next_ig_at = time.monotonic() + ig_delay

            if settings.youtube_target_channel_ids and now >= next_yt_check_at:
                try:
                    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
                        discord_client = DiscordClient(
                            bot_token=settings.discord_bot_token,
                            http_client=http_client,
                        )
                        check_pending_upcoming_and_retries(
                            settings=settings,
                            http_client=http_client,
                            discord_client=discord_client,
                            db=db,
                            dry_run=args.dry_run,
                        )
                except Exception as exc:
                    logger.error("Unhandled error in YouTube upcoming/retry check: %s", exc)
                next_yt_check_at = time.monotonic() + yt_check_interval

            wakeup = next_fans_at
            if x_enabled:
                wakeup = min(wakeup, next_x_at)
            if ig_enabled:
                wakeup = min(wakeup, next_ig_at)
            if settings.youtube_target_channel_ids:
                wakeup = min(wakeup, next_yt_check_at)
            sleep_for = max(1.0, wakeup - time.monotonic())
            stop_event.wait(timeout=sleep_for)

    logger.info("sns-bot scheduler stopped.")
    return 0


def _cmd_youtube_serve(args: argparse.Namespace, settings: Settings) -> int:
    if not settings.youtube_callback_url:
        print(
            "YOUTUBE_CALLBACK_URL is required (e.g. https://your-bot.duckdns.org)",
            file=sys.stderr,
        )
        return 1
    notifier = build_youtube_notifier(settings, dry_run=args.dry_run)
    logger.info(
        "Starting standalone YouTube ytnoti server on %s:%d",
        settings.youtube_webhook_host,
        settings.youtube_webhook_port,
    )
    notifier.run(host=settings.youtube_webhook_host, port=settings.youtube_webhook_port)
    return 0


def _cmd_test_youtube(args: argparse.Namespace, settings: Settings, db: Database) -> int:
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token,
            http_client=http_client,
        )
        status = process_youtube_video_event(
            video_id=args.video_id,
            settings=settings,
            http_client=http_client,
            discord_client=discord_client,
            db=db,
            dry_run=args.dry_run,
        )
        print(f"YouTube test result for {args.video_id}: {status}")
    return 0


def _cmd_test_discord(args: argparse.Namespace, settings: Settings) -> int:
    targets = [args.channel_id] if args.channel_id else settings.fans_target_channel_ids
    primary = targets[0] if targets else None
    webhook_url = settings.webhook_url_for_source("fans")
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token, http_client=http_client
        )
        for cid in targets:
            msg_id = discord_client.send_message(
                channel_id=cid,
                content=args.message,
                webhook_url=webhook_url,
                thread_id=cid if (webhook_url and cid != primary) else None,
            )
            print(f"Sent test message to channel {cid} -> message_id={msg_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sns-bot", description="SNS to Discord Bot")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run one polling and delivery cycle")
    run_p.add_argument(
        "--source",
        choices=["all", "fans", "x", "ig"],
        default="all",
        help="Which polling source to run (default: all)",
    )
    run_p.add_argument(
        "--dry-run", action="store_true", help="Fetch and format without sending or saving"
    )

    start_p = sub.add_parser("start", help="Run continuously on a 5-minute schedule")
    start_p.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Polling interval in seconds (default: POLL_INTERVAL_SECONDS=300)",
    )
    start_p.add_argument(
        "--dry-run", action="store_true", help="Fetch and format without sending or saving"
    )

    boot_p = sub.add_parser("bootstrap-fans", help="Load initial/renewed FANS tokens into SQLite")
    boot_p.add_argument(
        "--file",
        default="data/fans-bootstrap.json",
        help="Path to JSON with clientUuid/accessToken/refreshToken",
    )
    boot_p.add_argument("--access-token", default=None)
    boot_p.add_argument("--refresh-token", default=None)
    boot_p.add_argument("--client-uuid", default=None)

    sub.add_parser("status", help="Show current session and baseline status")

    test_p = sub.add_parser(
        "test-discord", help="Send a test message to configured Discord channels"
    )
    test_p.add_argument(
        "--channel-id", default=None, help="Specific channel/thread ID (defaults to all targets)"
    )
    test_p.add_argument("--message", default="[sns-bot] Connectivity & permission test OK.")

    yt_serve_p = sub.add_parser("youtube-serve", help="Run standalone YouTube ytnoti WebSub server")
    yt_serve_p.add_argument(
        "--dry-run", action="store_true", help="Inspect and format without sending or saving"
    )

    yt_test_p = sub.add_parser("test-youtube", help="Test YouTube inspection and Discord delivery")
    yt_test_p.add_argument("video_id", help="YouTube video ID (e.g. -LSUMfUpgh4)")
    yt_test_p.add_argument(
        "--dry-run", action="store_true", help="Inspect and format without sending or saving"
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = Settings()
    secrets = [
        s
        for s in (
            settings.discord_bot_token,
            settings.fans_webhook_url,
            settings.youtube_webhook_url,
            settings.x_webhook_url,
            settings.ig_webhook_url,
            settings.gemini_api_key,
            settings.youtube_webhook_secret,
            settings.x_auth_token,
            settings.ig_session_id,
        )
        if s
    ]
    setup_logging(
        log_dir=settings.log_dir,
        level=settings.log_level,
        secrets=secrets,
    )

    db = Database(settings.db_path)
    try:
        if args.command == "bootstrap-fans":
            return _cmd_bootstrap_fans(args, settings, db)
        if args.command == "status":
            return _cmd_status(settings, db)
        if args.command == "run":
            return _cmd_run(args, settings, db)
        if args.command == "start":
            return _cmd_start(args, settings, db)
        if args.command == "test-discord":
            return _cmd_test_discord(args, settings)
        if args.command == "youtube-serve":
            return _cmd_youtube_serve(args, settings)
        if args.command == "test-youtube":
            return _cmd_test_youtube(args, settings, db)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
