"""CLI entry point for sns-discord-bot."""

import argparse
import contextlib
import json
import logging
import signal
import sys
import threading
import time
from pathlib import Path

import httpx

from sns_bot.config import Settings
from sns_bot.discord.client import DiscordClient
from sns_bot.logging_config import setup_logging
from sns_bot.runner import run_source_cycle
from sns_bot.sources.fans.auth import SOURCE_NAME as FANS_SOURCE
from sns_bot.sources.fans.auth import FansAuthExpiredError, FansAuthManager
from sns_bot.sources.fans.client import FansClient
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
    return 0


def _cmd_run(args: argparse.Namespace, settings: Settings, db: Database) -> int:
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
                dry_run=args.dry_run,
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
        run_args = argparse.Namespace(dry_run=args.dry_run)
        next_fans_at = 0.0
        next_yt_check_at = 0.0

        while not stop_event.is_set():
            now = time.monotonic()
            if now >= next_fans_at:
                try:
                    _cmd_run(run_args, settings, db)
                except Exception as exc:
                    logger.error("Unhandled error in scheduled FANS cycle: %s", exc)
                next_fans_at = time.monotonic() + interval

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
    with httpx.Client(timeout=settings.http_timeout_seconds) as http_client:
        discord_client = DiscordClient(
            bot_token=settings.discord_bot_token, http_client=http_client
        )
        for cid in targets:
            msg_id = discord_client.send_message(
                channel_id=cid,
                content=args.message,
            )
            print(f"Sent test message to channel {cid} -> message_id={msg_id}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sns-bot", description="SNS to Discord Bot")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run one polling and delivery cycle")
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
            settings.gemini_api_key,
            settings.youtube_webhook_secret,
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
