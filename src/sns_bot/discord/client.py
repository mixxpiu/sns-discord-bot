"""Discord Bot REST API v10 client (no Gateway WebSocket required)."""

import json
import logging
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"


class DiscordPermanentError(RuntimeError):
    """Non-transient Discord error (invalid token, missing permissions, unknown channel)."""


class DiscordClient:
    """Sends messages and media attachments using a Discord Webhook URL or Bot Token."""

    def __init__(self, bot_token: str | None, http_client: httpx.Client) -> None:
        self.bot_token = bot_token.strip() if bot_token and bot_token.strip() else None
        self.http_client = http_client

    def _headers(self) -> dict[str, str]:
        if not self.bot_token:
            raise DiscordPermanentError("DISCORD_BOT_TOKEN is not configured")
        return {
            "Authorization": f"Bot {self.bot_token}",
        }

    def _send_payload(
        self,
        url: str,
        headers: dict[str, str],
        target_label: str,
        payload: dict[str, Any],
        attachments: list[Path],
        max_attempts: int = 4,
    ) -> str:
        """Send JSON or multipart payload to a Discord endpoint with retry on 429/5xx."""
        for attempt in range(1, max_attempts + 1):
            if not attachments:
                resp = self.http_client.post(
                    url,
                    headers=headers,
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
                        headers=headers,
                        data={"payload_json": json.dumps(payload)},
                        files=multipart_files,
                    )

            if resp.status_code in (200, 201):
                data = resp.json()
                return str(data["id"])

            if resp.status_code == 429:
                retry_after = self._extract_retry_after(resp)
                logger.warning(
                    "Discord rate limited (429) on %s; sleeping %.2fs (attempt %d/%d)",
                    target_label,
                    retry_after,
                    attempt,
                    max_attempts,
                )
                time.sleep(retry_after)
                continue

            if resp.status_code in (401, 403, 404):
                raise DiscordPermanentError(
                    f"Discord permanent error {resp.status_code} on {target_label}: {resp.text}"
                )

            if resp.status_code >= 500 and attempt < max_attempts:
                delay = 2**attempt
                logger.warning(
                    "Discord server error %d on %s; retrying in %ds",
                    resp.status_code,
                    target_label,
                    delay,
                )
                time.sleep(delay)
                continue

            resp.raise_for_status()

        raise RuntimeError(
            f"Exceeded max attempts ({max_attempts}) sending to Discord {target_label}"
        )

    def send_message(
        self,
        channel_id: str,
        content: str,
        files: list[Path] | None = None,
        allowed_mentions: dict[str, Any] | None = None,
        reply_to_message_id: str | None = None,
        components: list[dict[str, Any]] | None = None,
        webhook_url: str | None = None,
        thread_id: str | None = None,
        max_attempts: int = 4,
    ) -> str:
        """Post a message (with optional files) via Discord Webhook or Bot Token."""
        attachments = files or []
        payload: dict[str, Any] = {}
        if content:
            payload["content"] = content
        if allowed_mentions is not None:
            payload["allowed_mentions"] = allowed_mentions
        if components:
            payload["components"] = components

        if webhook_url:
            params: dict[str, str] = {"wait": "true", "with_components": "true"}
            if thread_id:
                params["thread_id"] = thread_id
            sep = "&" if "?" in webhook_url else "?"
            url = f"{webhook_url}{sep}{urlencode(params)}"
            label = (
                f"webhook(thread={thread_id})"
                if thread_id
                else f"webhook(channel={channel_id})"
            )
            return self._send_payload(
                url, {}, label, payload, attachments, max_attempts=max_attempts
            )

        if reply_to_message_id is not None:
            payload["message_reference"] = {
                "message_id": reply_to_message_id,
                "fail_if_not_exists": False,
            }
        url = f"{DISCORD_API_BASE}/channels/{channel_id}/messages"
        return self._send_payload(
            url,
            self._headers(),
            f"channel {channel_id}",
            payload,
            attachments,
            max_attempts=max_attempts,
        )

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
        url = f"{DISCORD_API_BASE}/channels/{target_channel_id}/messages"
        return self._send_payload(
            url,
            self._headers(),
            f"channel {target_channel_id}",
            payload,
            [],
            max_attempts=max_attempts,
        )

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
