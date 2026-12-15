"""Fetch and classify YouTube video metadata without a YouTube Data API key."""

import json
import re
from enum import StrEnum

import httpx
from pydantic import BaseModel

from sns_bot.models import MediaItem, MediaType, Post
from sns_bot.sources.text_utils import extract_member_codes, strip_trailing_hashtags

SOURCE_NAME = "youtube"

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
_PLAYER_RESPONSE_RE = re.compile(
    r"ytInitialPlayerResponse\s*=\s*(\{.*?\});\s*(?:var|const|let|</script>)"
)


class YouTubeVideoKind(StrEnum):
    VIDEO = "video"
    SHORTS = "shorts"
    UPCOMING = "upcoming"
    LIVE = "live"
    LIVE_VOD = "live_vod"


class YouTubeVideoInfo(BaseModel):
    video_id: str
    title: str
    channel_name: str
    channel_id: str
    url: str
    thumbnail_url: str | None = None
    published_at: str
    kind: YouTubeVideoKind


def _is_youtube_shorts(video_id: str, http_client: httpx.Client) -> bool:
    """YouTube returns HTTP 200 on /shorts/<id> for Shorts, and 303 redirect otherwise."""
    resp = http_client.get(
        f"https://www.youtube.com/shorts/{video_id}",
        headers=_BROWSER_HEADERS,
        follow_redirects=False,
    )
    return resp.status_code == 200


def _extract_player_response(html: str) -> dict:
    match = _PLAYER_RESPONSE_RE.search(html)
    if not match:
        raise ValueError("ytInitialPlayerResponse not found in YouTube watch page")
    return json.loads(match.group(1))


def inspect_youtube_video(
    video_id: str,
    http_client: httpx.Client,
    fallback_title: str = "",
    fallback_channel_name: str = "",
    fallback_channel_id: str = "",
    fallback_published_at: str = "",
) -> YouTubeVideoInfo:
    """Inspect a YouTube video ID via /shorts/ check and watch-page ytInitialPlayerResponse."""
    is_shorts = _is_youtube_shorts(video_id, http_client)

    watch_resp = http_client.get(
        f"https://www.youtube.com/watch?v={video_id}",
        headers=_BROWSER_HEADERS,
        follow_redirects=True,
    )
    watch_resp.raise_for_status()
    data = _extract_player_response(watch_resp.text)

    vd = data.get("videoDetails", {})
    mf = data.get("microformat", {}).get("playerMicroformatRenderer", {})
    live_details = mf.get("liveBroadcastDetails", {})

    is_upcoming = bool(vd.get("isUpcoming"))
    is_live = bool(vd.get("isLive")) or bool(live_details.get("isLiveNow"))
    is_live_content = bool(vd.get("isLiveContent"))

    if is_upcoming:
        kind = YouTubeVideoKind.UPCOMING
    elif is_live:
        kind = YouTubeVideoKind.LIVE
    elif is_shorts:
        kind = YouTubeVideoKind.SHORTS
    elif is_live_content:
        kind = YouTubeVideoKind.LIVE_VOD
    else:
        kind = YouTubeVideoKind.VIDEO

    url = (
        f"https://www.youtube.com/shorts/{video_id}"
        if kind == YouTubeVideoKind.SHORTS
        else f"https://www.youtube.com/watch?v={video_id}"
    )

    thumbnails = vd.get("thumbnail", {}).get("thumbnails") or []
    thumb_url = (
        str(thumbnails[-1]["url"])
        if thumbnails and isinstance(thumbnails[-1], dict) and thumbnails[-1].get("url")
        else f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    )

    return YouTubeVideoInfo(
        video_id=video_id,
        title=vd.get("title") or fallback_title,
        channel_name=vd.get("author") or fallback_channel_name,
        channel_id=vd.get("channelId") or fallback_channel_id,
        url=url,
        thumbnail_url=thumb_url,
        published_at=mf.get("publishDate") or mf.get("uploadDate") or fallback_published_at,
        kind=kind,
    )


def to_post(info: YouTubeVideoInfo) -> Post:
    """Convert classified YouTube metadata into a normalized Post."""
    media = (
        [
            MediaItem(
                media_type=MediaType.IMAGE,
                url=info.thumbnail_url,
                thumbnail_url=info.thumbnail_url,
            )
        ]
        if info.thumbnail_url
        else []
    )
    return Post(
        source=SOURCE_NAME,
        post_id=info.video_id,
        author=info.channel_name,
        author_code=info.channel_id,
        member_codes=extract_member_codes(info.title),
        text=strip_trailing_hashtags(info.title),
        url=info.url,
        published_at=info.published_at,
        is_premium=False,
        media=media,
    )
