"""Application configuration loaded from environment variables / .env."""

from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field, computed_field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_discord_channel_id(raw: str) -> str:
    """Extract a Discord channel or thread ID from a URL or raw numeric string."""
    value = raw.strip()
    if not value:
        raise ValueError("Empty Discord channel target")

    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        parts = [p for p in parsed.path.split("/") if p]
        if not parts or not parts[-1].isdigit():
            raise ValueError(f"Invalid Discord channel URL: {raw}")
        return parts[-1]

    if not value.isdigit():
        raise ValueError(f"Invalid Discord channel ID: {raw}")
    return value


class Settings(BaseSettings):
    """Runtime settings for sns-discord-bot."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    discord_bot_token: str | None = None
    fans_target_channels: str = Field(..., min_length=1)
    fans_webhook_url: str | None = None

    fans_group_id: str = "14"
    fans_group_code: str = "nmixx"
    fans_category: str = "ARTIST"
    fans_ping_role_id: str | None = None
    fans_member_role_ids: str = ""
    fans_forward_secondary_channels: bool = False
    fans_ping_secondary_channels: bool = False
    fans_client_version: str = "2.2649.3"
    fans_language: str = "en"
    fans_refresh_threshold_seconds: int = 7200

    youtube_target_channels: str = ""
    youtube_webhook_url: str | None = None
    youtube_channel_ids: str = "UCnUAyD4t2LkvW68YrDh7fDg,UCcSs_ahfAdcXif9ytpARdfQ"
    youtube_ping_role_id: str | None = None
    youtube_ping_secondary_channels: bool = False
    youtube_callback_url: str | None = None
    youtube_webhook_host: str = "0.0.0.0"
    youtube_webhook_port: int = 8000
    youtube_webhook_secret: str | None = None
    youtube_upcoming_check_seconds: int = 60

    x_target_channels: str = ""
    x_webhook_url: str | None = None
    x_list_id: str = ""
    x_auth_token: str | None = None
    x_session_path: Path = Path("data/x_session")
    x_ping_role_id: str | None = None
    x_ping_secondary_channels: bool = False
    x_include_retweets: bool = False
    x_include_replies: bool = False
    x_poll_interval_seconds: int = 600
    x_poll_jitter_seconds: int = 120

    ig_target_channels: str = ""
    ig_webhook_url: str | None = None
    ig_usernames: str = "nmixx_official,jypjapan_nmixx"
    ig_session_path: Path = Path("data/ig_session.json")
    ig_session_id: str | None = None
    ig_ping_role_id: str | None = None
    ig_ping_secondary_channels: bool = False
    ig_poll_interval_seconds: int = 900
    ig_poll_jitter_seconds: int = 180
    ig_max_post_age_hours: int = 48

    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.1-flash-lite"
    translate_target_lang: str = "vi"

    db_path: Path = Path("data/bot.db")
    log_dir: Path = Path("data/logs")
    log_level: str = "INFO"

    http_timeout_seconds: float = 30.0
    poll_interval_seconds: int = 300
    image_max_bytes: int = 8 * 1024 * 1024
    video_max_bytes: int = 7 * 1024 * 1024
    retry_base_seconds: int = 60
    retry_max_attempts: int = 10

    quiet_hours_timezone: str = "Asia/Seoul"
    quiet_hours_start: int | None = 1
    quiet_hours_end: int | None = 8

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        return v.strip().upper()

    @computed_field
    @property
    def fans_target_channel_ids(self) -> list[str]:
        """Parsed, deduplicated list of Discord channel/thread IDs for FANS."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.fans_target_channels.split(","):
            item = item.strip()
            if not item:
                continue
            cid = parse_discord_channel_id(item)
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
        if not result:
            raise ValueError("FANS_TARGET_CHANNELS must contain at least one channel/thread")
        return result

    @computed_field
    @property
    def fans_member_role_map(self) -> dict[str, str]:
        """Map lowercased artist code (e.g. 'haewon') to Discord role ID."""
        mapping: dict[str, str] = {}
        for item in self.fans_member_role_ids.split(","):
            item = item.strip()
            if not item or ":" not in item:
                continue
            code, role_id = item.split(":", 1)
            code = code.strip().lower()
            role_id = role_id.strip()
            if code and role_id.isdigit():
                mapping[code] = role_id
        return mapping

    @computed_field
    @property
    def youtube_target_channel_ids(self) -> list[str]:
        """Parsed, deduplicated list of Discord channel/thread IDs for YouTube."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.youtube_target_channels.split(","):
            item = item.strip()
            if not item:
                continue
            cid = parse_discord_channel_id(item)
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
        return result

    @computed_field
    @property
    def youtube_tracked_channel_ids(self) -> list[str]:
        """Parsed, deduplicated list of YouTube channel IDs to track."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.youtube_channel_ids.split(","):
            cid = item.strip()
            if cid and cid not in seen:
                seen.add(cid)
                result.append(cid)
        return result

    @computed_field
    @property
    def x_target_channel_ids(self) -> list[str]:
        """Parsed, deduplicated list of Discord channel/thread IDs for X."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.x_target_channels.split(","):
            item = item.strip()
            if not item:
                continue
            cid = parse_discord_channel_id(item)
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
        return result

    @computed_field
    @property
    def x_resolved_list_id(self) -> str | None:
        """Numeric X List ID extracted from a URL or raw ID."""
        raw = self.x_list_id.strip()
        if not raw:
            return None
        return parse_discord_channel_id(raw)

    @computed_field
    @property
    def ig_target_channel_ids(self) -> list[str]:
        """Parsed, deduplicated list of Discord channel/thread IDs for Instagram."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.ig_target_channels.split(","):
            item = item.strip()
            if not item:
                continue
            cid = parse_discord_channel_id(item)
            if cid not in seen:
                seen.add(cid)
                result.append(cid)
        return result

    @computed_field
    @property
    def ig_tracked_usernames(self) -> list[str]:
        """Parsed, deduplicated list of Instagram usernames to track."""
        seen: set[str] = set()
        result: list[str] = []
        for item in self.ig_usernames.split(","):
            uname = item.strip().lstrip("@").lower()
            if uname and uname not in seen:
                seen.add(uname)
                result.append(uname)
        return result

    def webhook_url_for_source(self, source: str) -> str | None:
        """Return configured Discord Webhook URL for a source, if any."""
        mapping = {
            "fans": self.fans_webhook_url,
            "youtube": self.youtube_webhook_url,
            "x": self.x_webhook_url,
            "ig": self.ig_webhook_url,
        }
        raw = mapping.get(source)
        return raw.strip() if raw and raw.strip() else None
