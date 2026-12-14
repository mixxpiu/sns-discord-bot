"""Discord Webhook REST client."""

import json
import logging
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger(__name__)


class DiscordPermanentError(RuntimeError):
    """Non-transient Discord error (invalid webhook, unknown thread, bad payload)."""


class DiscordClient:
    """Sends messages and media attachments using Discord Webhook URLs."""

    def __init__(self, http_client: httpx.Client) -> None:
        self.http_client = http_client

    def _send_payload(
        self,
        url: str,
        target_label: str,
        payload: dict[str, Any],
        attachments: list[Path],
        max_attempts: int = 4,
    ) -> str:
        """Send JSON or multipart payload to a Discord webhook with retry on 429/5xx."""
        for attempt in range(1, max_attempts + 1):
            if not attachments:
                resp = self.http_client.post(url, json=payload)
            else:
                with ExitStack() as stack:
                    multipart_files = []
                    for idx, path in enumerate(attachments):
                        fh = stack.enter_context(path.open("rb"))
                        multipart_files.append((f"files[{idx}]", (path.name, fh)))
                    resp = self.http_client.post(
                        url,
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
        components: list[dict[str, Any]] | None = None,
        webhook_url: str | None = None,
        thread_id: str | None = None,
        max_attempts: int = 4,
    ) -> str:
        """Post a message (with optional files and components) via Discord Webhook."""
        if not webhook_url:
            raise DiscordPermanentError(f"Webhook URL is not configured for target {channel_id}")

        attachments = files or []
        payload: dict[str, Any] = {}
        if content:
            payload["content"] = content
        if allowed_mentions is not None:
            payload["allowed_mentions"] = allowed_mentions
        if components:
            payload["components"] = components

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
        return self._send_payload(url, label, payload, attachments, max_attempts=max_attempts)

    @staticmethod
    def _extract_retry_after(resp: httpx.Response) -> float:
        header_val = resp.headers.get("Retry-After")
        if header_val:
            try:
                return max(0.5, float(header_val))
            except ValueError:
                pass
        try:
            body = resp.json()
            return max(0.5, float(body.get("retry_after", 2.0)))
        except Exception:
            return 2.0
