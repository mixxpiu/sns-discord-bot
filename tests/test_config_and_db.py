"""Tests for config parsing, secret redaction, and SQLite persistence."""

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sns_bot.config import Settings, parse_discord_channel_id
from sns_bot.logging_config import SecretRedactingFilter
from sns_bot.storage.db import Database


def test_parse_discord_channel_id_url_and_raw() -> None:
    assert (
        parse_discord_channel_id(
            "https://discord.com/channels/1397444632694231040/1581649419000873182"
        )
        == "1581649419000873182"
    )
    assert parse_discord_channel_id(" 1581649515276935198 ") == "1581649515276935198"


def test_settings_deduplicates_target_channels(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DISCORD_BOT_TOKEN=test_token_1234567890\n"
        "FANS_TARGET_CHANNELS=https://discord.com/channels/1/111,111,222\n"
        "FANS_MEMBER_ROLE_IDS=lily:10,haewon:20\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.fans_target_channel_ids == ["111", "222"]
    assert settings.fans_member_role_map == {"lily": "10", "haewon": "20"}
    assert settings.poll_interval_seconds == 300


def test_cli_start_parser() -> None:
    from sns_bot.main import build_parser

    args = build_parser().parse_args(["start"])
    assert args.command == "start"
    assert args.interval is None
    assert args.dry_run is False


def test_secret_redacting_filter() -> None:
    filt = SecretRedactingFilter(["my-secret-bot-token"])
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg=(
            "Header Authorization: Bot my-secret-bot-token and "
            "Bearer eyJaaaaaaaaaa.bbbbbbbbbb.cccccccccc"
        ),
        args=(),
        exc_info=None,
    )
    assert filt.filter(record)
    assert "my-secret-bot-token" not in record.msg
    assert "eyJaaaaaaaaaa" not in record.msg


def test_db_atomic_session_and_per_target_dedupe(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    try:
        exp = (datetime.now(UTC) + timedelta(hours=24)).isoformat()
        db.save_auth_session_atomic("fans", "acc1", "ref1", "uuid-1", exp)
        session = db.get_auth_session("fans")
        assert session is not None
        assert session.access_token == "acc1"
        assert session.refresh_token == "ref1"

        db.mark_posted("fans", "100", "chan_a", "2026-12-13T10:00:00+00:00", "msg_1")
        assert db.is_posted("fans", "100", "chan_a") is True
        assert db.is_posted("fans", "100", "chan_b") is False
        assert db.any_posted_for_source("fans", "100") is True
    finally:
        db.close()


def test_quiet_hours_kst() -> None:
    from zoneinfo import ZoneInfo

    from sns_bot.main import _is_quiet_hours

    settings = Settings(
        discord_bot_token="bot_token_1234567890",
        fans_target_channels="111",
        quiet_hours_timezone="Asia/Seoul",
        quiet_hours_start=1,
        quiet_hours_end=8,
    )
    kst = ZoneInfo("Asia/Seoul")

    in_quiet, wait_sec = _is_quiet_hours(settings, datetime(2026, 12, 14, 1, 30, tzinfo=kst))
    assert in_quiet is True
    assert 6.4 * 3600 <= wait_sec <= 6.6 * 3600

    out_quiet, wait_sec2 = _is_quiet_hours(settings, datetime(2026, 12, 14, 8, 0, tzinfo=kst))
    assert out_quiet is False
    assert wait_sec2 == 0.0

    before_quiet, _ = _is_quiet_hours(settings, datetime(2026, 12, 14, 0, 59, tzinfo=kst))
    assert before_quiet is False
