import json
from pathlib import Path

import httpx
import respx

from sns_bot.config import Settings
from sns_bot.discord.client import DiscordClient
from sns_bot.sources.youtube.metadata import YouTubeVideoKind, inspect_youtube_video
from sns_bot.sources.youtube.notifier import (
    check_pending_upcoming_and_retries,
    process_youtube_video_event,
)
from sns_bot.storage.db import Database


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        fans_target_channels="111",
        youtube_target_channels="111",
        youtube_webhook_url="https://discord.com/api/webhooks/yt_wh/tok",
        youtube_channel_ids="UCnUAyD4t2LkvW68YrDh7fDg,UCcSs_ahfAdcXif9ytpARdfQ",
        youtube_ping_role_id="1453373921134117026",
        youtube_ping_secondary_channels=False,
        gemini_api_key="gemini_key_123",
        db_path=tmp_path / "bot.db",
        log_dir=tmp_path / "logs",
    )


def _watch_html(
    *,
    title: str = "Test Video",
    author: str = "NMIXX",
    channel_id: str = "UCnUAyD4t2LkvW68YrDh7fDg",
    is_upcoming: bool = False,
    is_live: bool = False,
    is_live_content: bool = False,
    is_live_now: bool = False,
) -> str:
    payload = {
        "videoDetails": {
            "title": title,
            "author": author,
            "channelId": channel_id,
            "isUpcoming": is_upcoming,
            "isLive": is_live,
            "isLiveContent": is_live_content,
        },
        "microformat": {
            "playerMicroformatRenderer": {
                "publishDate": "2026-12-13T12:00:00+00:00",
                "liveBroadcastDetails": {"isLiveNow": is_live_now} if is_live_content else {},
            }
        },
    }
    return f"<html><script>var ytInitialPlayerResponse = {json.dumps(payload)};</script></html>"


@respx.mock
def test_inspect_youtube_video_classifies_shorts_and_live() -> None:
    respx.get("https://www.youtube.com/shorts/short1").mock(return_value=httpx.Response(200))
    respx.get("https://www.youtube.com/watch?v=short1").mock(
        return_value=httpx.Response(200, text=_watch_html(title="My Short"))
    )

    respx.get("https://www.youtube.com/shorts/live1").mock(
        return_value=httpx.Response(303, headers={"location": "https://www.youtube.com/watch?v=live1"})
    )
    respx.get("https://www.youtube.com/watch?v=live1").mock(
        return_value=httpx.Response(
            200,
            text=_watch_html(
                title="Live Stream!", is_live=True, is_live_content=True, is_live_now=True
            ),
        )
    )

    with httpx.Client() as client:
        short_info = inspect_youtube_video("short1", client)
        assert short_info.kind == YouTubeVideoKind.SHORTS
        assert short_info.url == "https://www.youtube.com/shorts/short1"

        live_info = inspect_youtube_video("live1", client)
        assert live_info.kind == YouTubeVideoKind.LIVE
        assert live_info.url == "https://www.youtube.com/watch?v=live1"


def test_youtube_to_post_parses_member_hashtags_and_strips_only_trailing() -> None:
    from sns_bot.sources.youtube.metadata import YouTubeVideoInfo, to_post

    info = YouTubeVideoInfo(
        video_id="yt1",
        title='AAA "That part" #1 🎼 #NMIXX #LILY #HeavySerenade',
        channel_name="NMIXX",
        channel_id="UCnUAyD4t2LkvW68YrDh7fDg",
        url="https://www.youtube.com/shorts/yt1",
        thumbnail_url="https://i.ytimg.com/vi/yt1/hqdefault.jpg",
        published_at="2026-12-15T09:00:00+00:00",
        kind=YouTubeVideoKind.SHORTS,
    )
    post = to_post(info)
    assert post.member_codes == ["lily"]
    assert post.text == 'AAA "That part" #1 🎼'


@respx.mock
def test_youtube_upcoming_skips_then_sends_when_live_and_ignores_edits(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)

    respx.get("https://www.youtube.com/shorts/vid_live").mock(
        return_value=httpx.Response(303, headers={"location": "https://www.youtube.com/watch?v=vid_live"})
    )
    watch_route = respx.get("https://www.youtube.com/watch?v=vid_live").mock(
        side_effect=[
            httpx.Response(
                200,
                text=_watch_html(title="Waiting Room", is_upcoming=True, is_live_content=True),
            ),
            httpx.Response(
                200,
                text=_watch_html(
                    title="Live Now!", is_live=True, is_live_content=True, is_live_now=True
                ),
            ),
        ]
    )
    respx.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent"
    ).mock(
        return_value=httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Đang phát trực tiếp!"}]}}]},
        )
    )
    respx.head("https://i.ytimg.com/vi/vid_live/hqdefault.jpg").mock(
        return_value=httpx.Response(
            200, headers={"content-length": "4", "content-type": "image/jpeg"}
        )
    )
    respx.get("https://i.ytimg.com/vi/vid_live/hqdefault.jpg").mock(
        return_value=httpx.Response(200, content=b"JPEG", headers={"content-type": "image/jpeg"})
    )
    wh = "https://discord.com/api/webhooks/yt_wh/tok"
    primary_send = respx.post(f"{wh}?wait=true&with_components=true").mock(
        return_value=httpx.Response(200, json={"id": "msg_111"})
    )

    try:
        with httpx.Client() as http_client:
            discord_client = DiscordClient(http_client)

            # 1. Upcoming stream is skipped and queued in youtube_upcoming
            status1 = process_youtube_video_event(
                "vid_live", settings, http_client, discord_client, db
            )
            assert status1 == "upcoming_skipped"
            assert len(db.list_youtube_upcoming()) == 1
            assert primary_send.call_count == 0

            # 2. Periodic check (or edit event) catches live transition and delivers
            sent_live, retried = check_pending_upcoming_and_retries(
                settings, http_client, discord_client, db
            )
            assert sent_live == 1
            assert retried == 0
            assert db.list_youtube_upcoming() == []
            assert primary_send.call_count == 1

            import re

            raw_p = primary_send.calls[0].request.content.decode("utf-8", errors="ignore")
            m_p = re.search(r'name="payload_json"\r\n\r\n(\{.*?\})\r\n--', raw_p)
            assert m_p
            p_payload = json.loads(m_p.group(1))
            expected = "```\nĐang phát trực tiếp!\n```\n\u2800\n<@&1453373921134117026>"
            assert p_payload["content"] == expected
            assert p_payload["allowed_mentions"] == {"roles": ["1453373921134117026"]}
            assert p_payload["components"][0]["components"][0]["label"] == "Xem trên YouTube"
            assert "0_hqdefault.jpg" in raw_p

            # 3. Subsequent edit event on already-posted video is ignored without hitting YouTube
            calls_before = watch_route.call_count
            status3 = process_youtube_video_event(
                "vid_live", settings, http_client, discord_client, db
            )
            assert status3 == "already_posted"
            assert watch_route.call_count == calls_before
    finally:
        db.close()
