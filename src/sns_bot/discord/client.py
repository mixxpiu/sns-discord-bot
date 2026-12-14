"""Discord Bot REST API v10 client (no Gateway WebSocket required)."""

import json
import logging
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"


class DiscordPermanentError(RuntimeError):
    """Non-transient Discord error (invalid token, missing permissions, unknown channel)."""


class DiscordClient:
    """Sends messages and media attachments using a Discord Bot Token."""

    def __init__(self, bot_token: str, http_client: httpx.Client) -> None:
        self.bot_token = bot_token
        self.http_client = http_client

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bot {self.bot_token}",
        }

    def _send_payload(
        self,
        channel_id: str,
        payload: dict[str, Any],
        attachments: list[Path],
        max_attempts: int = 4,
    ) -> str:
        """Send JSON or multipart payload to a Discord channel with retry on 429/5xx."""
        url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"

        for attempt in range(1, max_attempts + 1):
            if not attachments:
                resp = self.http_client.post(
                    url,
                    headers=self._headers(),
                    json=payload,
                )
            else:
                with ExitStack() as stack:
                    multipart_files = []
                    for idx, path in enumerate(attachments):
                        fh = stack.enter_context(path.open("rb"))
                        multipart_files.append((f"files[{idx}]", (path.name, fh)))
                    resp = self.http_client.post(
                        url,
                        headers=self._headers(),
                        data={"payload_json": json.dumps(payload)},
                        files=multipart_files,
                    )

            if resp.status_code in (200, 201):
                data = resp.json()
                return str(data["id"])

            if resp.status_code == 429:
                retry_after = self._extract_retry_after(resp)
                logger.warning(
                    "Discord rate limited (429) on channel %s; sleeping %.2fs (attempt %d/%d)",
                    channel_id,
                    retry_after,
                    attempt,
                    max_attempts,
                )
                time.sleep(retry_after)
                continue

            if resp.status_code in (401, 403, 404):
                raise DiscordPermanentError(
                    f"Discord permanent error {resp.status_code} on channel "
                    f"{channel_id}: {resp.text}"
                )

            if resp.status_code >= 500 and attempt < max_attempts:
                delay = 2**attempt
                logger.warning(
                    "Discord server error %d on channel %s; retrying in %ds",
                    resp.status_code,
                    channel_id,
                    delay,
                )
                time.sleep(delay)
                continue

            resp.raise_for_status()

        raise RuntimeError(
            f"Exceeded max attempts ({max_attempts}) sending to Discord channel {channel_id}"
        )

    def send_message(
        self,
        channel_id: str,
        content: str,
        files: list[Path] | None = None,
        allowed_mentions: dict[str, Any] | None = None,
        reply_to_message_id: str | None = None,
        components: list[dict[str, Any]] | None = None,
        max_attempts: int = 4,
    ) -> str:
        """Post a message (with optional files) to a Discord channel or thread."""
        attachments = files or []
        payload: dict[str, Any] = {}
        if content:
            payload["content"] = content
        if allowed_mentions is not None:
            payload["allowed_mentions"] = allowed_mentions
        if reply_to_message_id is not None:
            payload["message_reference"] = {
                "message_id": reply_to_message_id,
                "fail_if_not_exists": False,
            }
        if components:
            payload["components"] = components
        return self._send_payload(channel_id, payload, attachments, max_attempts=max_attempts)

    def forward_message(
        self,
        target_channel_id: str,
        source_channel_id: str,
        source_message_id: str,
        max_attempts: int = 4,
    ) -> str:
        """Forward an existing Discord message (type=1) to another channel or thread."""
        payload: dict[str, Any] = {
            "message_reference": {
                "type": 1,
                "message_id": source_message_id,
                "channel_id": source_channel_id,
            }
        }
        return self._send_payload(target_channel_id, payload, [], max_attempts=max_attempts)

    @staticmethod
    def _extract_retry_after(resp: httpx.Response) -> float:
        try:
            body = resp.json()
            if "retry_after" in body:
                return float(body["retry_after"]) + 0.25
        except Exception:
            pass
        header_val = resp.headers.get("retry-after")
        if header_val:
            try:
                return float(header_val) + 0.25
            except ValueError:
                pass
        return 2.0
