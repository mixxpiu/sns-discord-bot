"""Media inspection and temporary download pipeline with size guards."""

import logging
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from sns_bot.config import Settings
from sns_bot.models import MediaItem, MediaType, Post

logger = logging.getLogger(__name__)


@dataclass
class PreparedMedia:
    """Downloaded files (inside a caller-owned temp dir) and fallback links."""

    files: list[Path] = field(default_factory=list)
    fallback_links: list[str] = field(default_factory=list)
    failed_count: int = 0


def _head_content_length(http_client: httpx.Client, url: str) -> tuple[int | None, str | None]:
    try:
        resp = http_client.head(url, follow_redirects=True)
        resp.raise_for_status()
        raw_len = resp.headers.get("content-length")
        content_type = resp.headers.get("content-type")
        length = int(raw_len) if raw_len and raw_len.isdigit() else None
        return length, content_type
    except httpx.HTTPError as exc:
        logger.debug("HEAD failed for %s: %s", url, exc)
        return None, None


def _pick_filename(item: MediaItem, url: str, content_type: str | None, index: int) -> str:
    name = item.filename_hint or Path(urlparse(url).path).name or f"media_{index}"
    lower = name.lower()
    if item.media_type == MediaType.IMAGE:
        # FANS serves JPEG bytes even when key/url ends in .heic
        if lower.endswith(".heic") or (content_type and "jpeg" in content_type and "." not in name):
            stem = name.rsplit(".", 1)[0] if "." in name else name
            name = f"{stem}.jpg"
    elif item.media_type == MediaType.VIDEO and "." not in name:
        name = f"{name}.mp4"
    return name


def _download_with_limit(
    http_client: httpx.Client,
    url: str,
    dest: Path,
    max_bytes: int,
) -> bool:
    """Stream-download url to dest, aborting if size exceeds max_bytes."""
    written = 0
    with http_client.stream("GET", url, follow_redirects=True) as resp:
        resp.raise_for_status()
        with dest.open("wb") as f:
            for chunk in resp.iter_bytes(chunk_size=65536):
                written += len(chunk)
                if written > max_bytes:
                    return False
                f.write(chunk)
    return written > 0


def prepare_media_for_post(
    post: Post,
    temp_dir: Path,
    http_client: httpx.Client,
    settings: Settings,
) -> PreparedMedia:
    """Download eligible media for a post according to size/premium rules."""
    result = PreparedMedia()
    if post.is_premium or not post.media:
        return result

    # Prioritize images before video/audio per business rules
    ordered_media = sorted(
        post.media,
        key=lambda m: 0 if m.media_type == MediaType.IMAGE else 1,
    )

    for idx, item in enumerate(ordered_media):
        if item.media_type == MediaType.IMAGE:
            _handle_image(item, idx, temp_dir, http_client, settings, result)
        elif item.media_type == MediaType.VIDEO:
            _handle_video(item, idx, temp_dir, http_client, settings, result)
        elif item.media_type == MediaType.AUDIO:
            _handle_audio(item, idx, temp_dir, http_client, settings, result)

    return result


def _handle_image(
    item: MediaItem,
    idx: int,
    temp_dir: Path,
    http_client: httpx.Client,
    settings: Settings,
    result: PreparedMedia,
) -> None:
    target_url = item.url
    if not target_url:
        return

    length, content_type = _head_content_length(http_client, target_url)
    if length is not None and length > settings.image_max_bytes:
        if item.thumbnail_url:
            logger.info(
                "Image %s exceeds %d bytes (%d); using thumbnail",
                idx,
                settings.image_max_bytes,
                length,
            )
            target_url = item.thumbnail_url
            _, content_type = _head_content_length(http_client, target_url)
        else:
            result.fallback_links.append(target_url)
            return

    filename = _pick_filename(item, target_url, content_type, idx)
    dest = temp_dir / f"{idx}_{filename}"
    try:
        ok = _download_with_limit(http_client, target_url, dest, settings.image_max_bytes)
        if ok:
            result.files.append(dest)
            return
        dest.unlink(missing_ok=True)
        if item.thumbnail_url and target_url != item.thumbnail_url:
            thumb_dest = temp_dir / f"{idx}_thumb.jpg"
            if _download_with_limit(
                http_client, item.thumbnail_url, thumb_dest, settings.image_max_bytes
            ):
                result.files.append(thumb_dest)
                return
            thumb_dest.unlink(missing_ok=True)
        result.fallback_links.append(item.url)
    except (httpx.HTTPError, OSError) as exc:
        dest.unlink(missing_ok=True)
        result.failed_count += 1
        logger.warning("Failed to download image %s: %s", target_url, exc)


def _handle_video(
    item: MediaItem,
    idx: int,
    temp_dir: Path,
    http_client: httpx.Client,
    settings: Settings,
    result: PreparedMedia,
) -> None:
    mp4_url = item.url
    if not mp4_url:
        if item.hls_url:
            result.fallback_links.append(item.hls_url)
        return

    length, content_type = _head_content_length(http_client, mp4_url)
    if length is None or length > settings.video_max_bytes:
        logger.info("Video %s too large or unknown size (%s); sending link", idx, length)
        result.fallback_links.append(mp4_url)
        return

    filename = _pick_filename(item, mp4_url, content_type, idx)
    dest = temp_dir / f"{idx}_{filename}"
    try:
        if _download_with_limit(http_client, mp4_url, dest, settings.video_max_bytes):
            result.files.append(dest)
        else:
            dest.unlink(missing_ok=True)
            result.fallback_links.append(mp4_url)
    except (httpx.HTTPError, OSError) as exc:
        dest.unlink(missing_ok=True)
        result.failed_count += 1
        logger.warning("Failed to download video %s: %s", mp4_url, exc)


def _handle_audio(
    item: MediaItem,
    idx: int,
    temp_dir: Path,
    http_client: httpx.Client,
    settings: Settings,
    result: PreparedMedia,
) -> None:
    if not item.url:
        return
    length, content_type = _head_content_length(http_client, item.url)
    if length is None or length > settings.video_max_bytes:
        result.fallback_links.append(item.url)
        return
    filename = _pick_filename(item, item.url, content_type, idx)
    dest = temp_dir / f"{idx}_{filename}"
    try:
        if _download_with_limit(http_client, item.url, dest, settings.video_max_bytes):
            result.files.append(dest)
        else:
            dest.unlink(missing_ok=True)
            result.fallback_links.append(item.url)
    except (httpx.HTTPError, OSError) as exc:
        dest.unlink(missing_ok=True)
        result.failed_count += 1
        logger.warning("Failed to download audio %s: %s", item.url, exc)
