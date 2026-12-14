"""Tests for media size rules, Discord formatting, and 429 rate-limit handling."""

from pathlib import Path

import httpx
import respx

from sns_bot.config import Settings
from sns_bot.discord.client import DISCORD_API_BASE, DiscordClient
from sns_bot.discord.formatter import DISCORD_MAX_CONTENT, format_post_chunks
from sns_bot.media import prepare_media_for_post
from sns_bot.models import MediaItem, MediaType, Post


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        discord_bot_token="test_token_1234567890",
        fans_target_channels="111",
        image_max_bytes=100,  # small thresholds for unit testing
        video_max_bytes=50,
        db_path=tmp_path / "bot.db",
        log_dir=tmp_path / "logs",
    )


@respx.mock
def test_media_rules_image_thumbnail_and_large_video_link(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    post = Post(
        source="fans",
        post_id="10",
        author="BAE",
        text="hello",
        url="https://app.fans/community/nmixx/post/abc",
        published_at="2026-12-13T10:00:00+00:00",
        media=[
            MediaItem(
                media_type=MediaType.IMAGE,
                url="https://img.app.fans/big.heic",
                thumbnail_url="https://img.app.fans/thumb.jpg",
            ),
            MediaItem(
                media_type=MediaType.VIDEO,
                url="https://img.app.fans/big.mp4",
            ),
        ],
    )

    respx.head("https://img.app.fans/big.heic").mock(
        return_value=httpx.Response(200, headers={"Content-Length": "500"})
    )
    respx.head("https://img.app.fans/thumb.jpg").mock(
        return_value=httpx.Response(
            200, headers={"Content-Length": "20", "Content-Type": "image/jpeg"}
        )
    )
    respx.get("https://img.app.fans/thumb.jpg").mock(
        return_value=httpx.Response(200, content=b"jpeg-bytes")
    )
    respx.head("https://img.app.fans/big.mp4").mock(
        return_value=httpx.Response(200, headers={"Content-Length": "200"})
    )

    with httpx.Client() as client:
        prepared = prepare_media_for_post(post, tmp_path, client, settings)

    assert len(prepared.files) == 1
    assert prepared.files[0].name.endswith(".jpg")
    assert prepared.fallback_links == ["https://img.app.fans/big.mp4"]


def test_formatter_truncates_long_text_without_post_url() -> None:
    post = Post(
        source="fans",
        post_id="11",
        author="JIWOO",
        text="A" * 2500,
        url="https://app.fans/community/nmixx/post/xyz",
        published_at="2026-12-13T10:00:00+00:00",
    )
    chunks = format_post_chunks(post, files=[], fallback_links=[])
    assert len(chunks) == 1
    assert len(chunks[0].content) <= DISCORD_MAX_CONTENT
    assert chunks[0].content.startswith("```\n")
    assert chunks[0].content.endswith("...\n```")
    assert "app.fans" not in chunks[0].content


@respx.mock
def test_discord_client_retries_on_429(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("sns_bot.discord.client.time.sleep", lambda _: None)
    route = respx.post(f"{DISCORD_API_BASE}/channels/111/messages").mock(
        side_effect=[
            httpx.Response(429, json={"retry_after": 0.1}),
            httpx.Response(200, json={"id": "999888"}),
        ]
    )

    with httpx.Client() as client:
        dc = DiscordClient("bot-tok", client)
        msg_id = dc.send_message("111", "hello")

    assert msg_id == "999888"
    assert route.call_count == 2


@respx.mock
def test_ping_role_id_formatting_and_allowed_mentions() -> None:
    import json

    post = Post(
        source="fans",
        post_id="12",
        author="HAEWON",
        text="hi",
        url="https://app.fans/community/nmixx/post/xyz",
        published_at="2026-12-13T10:00:00+00:00",
    )
    chunks = format_post_chunks(
        post,
        files=[],
        fallback_links=[],
        ping_role_id="999000",
        member_role_id="888000",
    )
    assert chunks[0].content == "<@&999000> <@&888000>\n\nhi\n```".replace("\nhi", "\n```\nhi")

    route = respx.post(f"{DISCORD_API_BASE}/channels/111/messages").mock(
        return_value=httpx.Response(200, json={"id": "123"})
    )
    with httpx.Client() as client:
        dc = DiscordClient("bot-tok", client)
        dc.send_message(
            "111",
            chunks[0].content,
            allowed_mentions={"roles": ["999000"]},
        )
    sent_payload = json.loads(route.calls[0].request.content)
    assert sent_payload["allowed_mentions"] == {"roles": ["999000"]}


@respx.mock
def test_gemini_translation_success_and_fallback(monkeypatch) -> None:
    from sns_bot.translator import GEMINI_API_BASE, translate_text

    monkeypatch.setattr("time.sleep", lambda _: None)
    url = f"{GEMINI_API_BASE}/gemini-3.1-flash-lite:generateContent"
    route = respx.post(url).mock(
        side_effect=[
            # First call: 429 -> retry -> 200
            httpx.Response(429, json={"error": "rate limit"}),
            httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "Xin chào"}]}}]},
            ),
            # Second call: 500 x 3 -> fallback to None
            httpx.Response(500, json={"error": "server error"}),
            httpx.Response(500, json={"error": "server error"}),
            httpx.Response(500, json={"error": "server error"}),
        ]
    )

    with httpx.Client() as client:
        ok = translate_text("안녕", "key-123", "gemini-3.1-flash-lite", "vi", client)
        fail = translate_text("안녕", "key-123", "gemini-3.1-flash-lite", "vi", client)

    assert ok == "Xin chào"
    assert fail is None
    assert route.call_count == 5

    post = Post(
        source="fans",
        post_id="13",
        author="HAEWON",
        text="안녕",
        url="https://app.fans/community/nmixx/post/xyz",
        published_at="2026-12-13T10:00:00+00:00",
    )
    translated_chunks = format_post_chunks(
        post, files=[], fallback_links=[], ping_role_id="999000", translated_text=ok
    )
    assert translated_chunks[0].content == "<@&999000>\n\n```\nXin chào\n```"

    fallback_chunks = format_post_chunks(
        post, files=[], fallback_links=[], ping_role_id="999000", translated_text=fail
    )
    assert fallback_chunks[0].content == "<@&999000>\n\n```\n안녕\n```"

    img_file = Path("tests/test_media_and_discord.py")
    with_media_chunks = format_post_chunks(
        post, files=[img_file], fallback_links=[], ping_role_id="999000", translated_text=ok
    )
    assert with_media_chunks[0].content == "<@&999000>\n\n```\nXin chào\n```\n\u2800"


@respx.mock
def test_split_over_10_files_and_reply_reference(tmp_path: Path) -> None:
    import json

    files = []
    for i in range(15):
        p = tmp_path / f"img_{i}.jpg"
        p.write_bytes(b"abc")
        files.append(p)

    post = Post(
        source="fans",
        post_id="14",
        author="HAEWON",
        text="15 photos",
        url="https://app.fans/community/nmixx/post/xyz",
        published_at="2026-12-13T10:00:00+00:00",
    )
    chunks = format_post_chunks(post, files=files, fallback_links=[])
    assert len(chunks) == 2
    assert len(chunks[0].files) == 10
    assert len(chunks[1].files) == 5
    assert chunks[1].content == ""

    route = respx.post(f"{DISCORD_API_BASE}/channels/111/messages").mock(
        return_value=httpx.Response(200, json={"id": "msg_b"})
    )
    with httpx.Client() as client:
        dc = DiscordClient("bot-tok", client)
        dc.send_message(
            "111",
            chunks[1].content,
            reply_to_message_id="msg_a",
        )
    sent_payload = json.loads(route.calls[0].request.content)
    assert sent_payload["message_reference"] == {
        "message_id": "msg_a",
        "fail_if_not_exists": False,
    }


@respx.mock
def test_discord_client_forward_message() -> None:
    import json

    route = respx.post(f"{DISCORD_API_BASE}/channels/222/messages").mock(
        return_value=httpx.Response(200, json={"id": "fwd_1"})
    )
    with httpx.Client() as client:
        dc = DiscordClient("bot-tok", client)
        fwd_id = dc.forward_message("222", "111", "msg_a")

    assert fwd_id == "fwd_1"
    sent_payload = json.loads(route.calls[0].request.content)
    assert sent_payload["message_reference"] == {
        "type": 1,
        "message_id": "msg_a",
        "channel_id": "111",
    }


@respx.mock
def test_build_source_link_components_and_send() -> None:
    import json

    from sns_bot.discord.formatter import build_source_link_components

    for source, expected_label in (
        ("fans", "Xem trên FANS"),
        ("youtube", "Xem trên YouTube"),
        ("x", "Xem trên X"),
        ("ig", "Xem trên Instagram"),
    ):
        post = Post(
            source=source,
            post_id="1",
            author="NMIXX",
            text="hi",
            url=f"https://example.com/{source}/1",
            published_at="2026-12-14T00:00:00+00:00",
        )
        comps = build_source_link_components(post)
        assert comps == [
            {
                "type": 1,
                "components": [
                    {
                        "type": 2,
                        "style": 5,
                        "label": expected_label,
                        "url": f"https://example.com/{source}/1",
                    }
                ],
            }
        ]

    route = respx.post(f"{DISCORD_API_BASE}/channels/111/messages").mock(
        return_value=httpx.Response(200, json={"id": "btn_1"})
    )
    yt_post = Post(
        source="youtube",
        post_id="1",
        author="NMIXX",
        text="hi",
        url="https://www.youtube.com/watch?v=abc",
        published_at="2026-12-14T00:00:00+00:00",
    )
    comps = build_source_link_components(yt_post)
    with httpx.Client() as client:
        dc = DiscordClient("bot-tok", client)
        dc.send_message("111", "hello", components=comps)

    sent_payload = json.loads(route.calls[0].request.content)
    assert sent_payload["components"] == comps


@respx.mock
def test_discord_client_webhook_primary_and_thread_without_bot_token() -> None:
    import json

    wh_url = "https://discord.com/api/webhooks/12345/secret_tok"
    primary_route = respx.post(f"{wh_url}?wait=true&with_components=true").mock(
        return_value=httpx.Response(200, json={"id": "wh_1"})
    )
    topic_route = respx.post(f"{wh_url}?wait=true&with_components=true&thread_id=999").mock(
        return_value=httpx.Response(200, json={"id": "wh_2"})
    )
    comps = [{"type": 1, "components": [{"type": 2, "style": 5, "label": "X", "url": "https://x.com"}]}]

    with httpx.Client() as client:
        dc = DiscordClient(None, client)
        mid1 = dc.send_message(
            "111", "main msg", components=comps, webhook_url=wh_url, thread_id=None
        )
        mid2 = dc.send_message(
            "999", "topic msg", components=comps, webhook_url=wh_url, thread_id="999"
        )

    assert mid1 == "wh_1"
    assert mid2 == "wh_2"
    assert "authorization" not in primary_route.calls[0].request.headers
    assert "authorization" not in topic_route.calls[0].request.headers
    assert json.loads(primary_route.calls[0].request.content)["components"] == comps
