from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from sns_bot.config import Settings
from sns_bot.discord.formatter import format_post_chunks
from sns_bot.models import MediaType
from sns_bot.sources.ig.client import IGClient
from sns_bot.sources.ig.mapper import ig_media_to_post


def _fake_ig_media(
    *,
    pk: str = "9001",
    code: str = "Dg5Dx1fkw4S",
    username: str = "nmixx_official",
    media_type: int = 1,
    product_type: str = "feed",
    caption: str = "New post!\nhttps://youtu.be/abc123\n#NMIXX #설윤 #SULLYOON",
    taken_at: datetime | None = None,
    thumbnail_url: str | None = "https://ig.example/photo.jpg",
    video_url: str | None = None,
    resources: list | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        pk=pk,
        code=code,
        media_type=media_type,
        product_type=product_type,
        caption_text=caption,
        taken_at=taken_at or datetime.now(UTC),
        thumbnail_url=thumbnail_url,
        video_url=video_url,
        resources=resources or [],
        user=SimpleNamespace(username=username, full_name="NMIXX"),
    )


def test_ig_media_to_post_skips_reels_and_keeps_youtube_links() -> None:
    reel = _fake_ig_media(media_type=2, product_type="clips", video_url="https://ig.example/r.mp4")
    assert ig_media_to_post(reel) is None

    feed_post = _fake_ig_media(
        caption="ㅤ⠀\nNew post!\nhttps://youtu.be/abc123\n#NMIXX #설윤 #SULLYOON"
    )
    post = ig_media_to_post(feed_post)
    assert post is not None
    assert post.post_id == "9001"
    assert post.text.startswith("New post!")
    assert post.member_codes == ["sullyoon"]
    assert "https://youtu.be/abc123" in post.text
    assert "#" not in post.text
    assert len(post.media) == 1
    assert post.media[0].media_type == MediaType.IMAGE


def test_ig_media_to_post_extracts_carousel_resources() -> None:
    carousel = _fake_ig_media(
        media_type=8,
        product_type="carousel_container",
        thumbnail_url=None,
        resources=[
            SimpleNamespace(media_type=1, thumbnail_url="https://ig.example/1.jpg", video_url=None),
            SimpleNamespace(
                media_type=2,
                thumbnail_url="https://ig.example/2_thumb.jpg",
                video_url="https://ig.example/2.mp4",
            ),
        ],
    )
    post = ig_media_to_post(carousel, fallback_username="jypjapan_nmixx")
    assert post is not None
    assert len(post.media) == 2
    assert post.media[0].media_type == MediaType.IMAGE
    assert post.media[1].media_type == MediaType.VIDEO
    assert post.media[1].url == "https://ig.example/2.mp4"


def test_ig_client_skips_old_pinned_posts_after_baseline(tmp_path: Path) -> None:
    session_file = tmp_path / "ig_session.json"
    session_file.write_text("{}", encoding="utf-8")
    settings = Settings(
        discord_bot_token="bot_token_1234567890",
        fans_target_channels="111",
        ig_target_channels="111,222",
        ig_usernames="nmixx_official",
        ig_session_path=session_file,
        ig_max_post_age_hours=48,
    )

    old_pinned = _fake_ig_media(
        pk="old_1", taken_at=datetime.now(UTC) - timedelta(days=30), caption="Old pinned"
    )
    fresh_post = _fake_ig_media(
        pk="new_1", taken_at=datetime.now(UTC) - timedelta(minutes=5), caption="Fresh!"
    )

    fake_cl = MagicMock()
    fake_cl.user_id_from_username.return_value = "47644670952"
    fake_cl.user_medias.return_value = [old_pinned, fresh_post]

    client = IGClient(settings)
    client._build_client = lambda: fake_cl  # type: ignore[method-assign]

    # Initial baseline (is_known_post=None) includes all posts so pinned posts are recorded
    baseline_posts = client.fetch_posts(is_known_post=None)
    assert [p.post_id for p in baseline_posts] == ["new_1", "old_1"]

    # Subsequent runs skip old unposted pinned posts (> 48h) and reuse cached user_id
    live_posts = client.fetch_posts(is_known_post=lambda _pid: False)
    assert [p.post_id for p in live_posts] == ["new_1"]
    assert fake_cl.user_id_from_username.call_count == 1


def test_formatter_renders_ig_account_tag_and_member_roles() -> None:
    post = ig_media_to_post(
        _fake_ig_media(username="nmixx_official", caption="Hi\n#해원 #설윤")
    )
    assert post is not None
    chunks = format_post_chunks(
        post,
        files=[],
        fallback_links=[],
        ping_role_id="999",
        member_role_ids=["111", "222"],
        translated_text="Xin chào",
    )
    expected = "<@&999> <@&111> <@&222>\n\n```\nXin chào\n```\n\u200b"
    assert chunks[0].content == expected
