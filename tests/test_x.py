from datetime import UTC, datetime
from types import SimpleNamespace

from sns_bot.discord.formatter import format_post_chunks
from sns_bot.main import _next_x_delay
from sns_bot.models import MediaType
from sns_bot.sources.x.mapper import tweet_to_post


def _fake_tweet(
    *,
    tid: str = "1001",
    username: str = "WE_NMIXX",
    text: str = "❤️🖤\n\n#NMIXX #엔믹스\n#설윤 #SULLYOON",
    urls: list | None = None,
    media: list | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=tid,
        text=text,
        url=f"https://x.com/{username}/status/{tid}",
        created_on=datetime(2026, 12, 13, 15, 0, tzinfo=UTC),
        author=SimpleNamespace(username=username, name="NMIXX"),
        urls=urls or [],
        media=media or [],
    )


def test_tweet_to_post_parses_multi_member_hashtags_and_strips_all_hashtags() -> None:
    tw = _fake_tweet(
        text="오늘도 화이팅!\n#NMIXX #엔믹스 #해원 #설윤 #SULLYOON https://t.co/abc123",
        media=[SimpleNamespace(type="photo", media_url_https="https://pbs.twimg.com/media/1.jpg")],
    )
    post = tweet_to_post(tw)
    assert post is not None
    assert post.member_codes == ["haewon", "sullyoon"]
    assert post.text == "오늘도 화이팅!"
    assert "#" not in post.text
    assert len(post.media) == 1
    assert post.media[0].media_type == MediaType.IMAGE
    assert post.media[0].url == "https://pbs.twimg.com/media/1.jpg"


def test_tweet_to_post_skips_youtube_and_tiktok_links() -> None:
    yt_tweet = _fake_tweet(
        tid="1002",
        text="New MV! https://t.co/shortyt #NMIXX",
        urls=[SimpleNamespace(url="https://t.co/shortyt", expanded_url="https://youtu.be/abc123")],
    )
    tt_tweet = _fake_tweet(
        tid="1003",
        text="Challenge! https://t.co/shorttt",
        urls=[
            SimpleNamespace(
                url="https://t.co/shorttt", expanded_url="https://vt.tiktok.com/ZSY123/"
            )
        ],
    )
    assert tweet_to_post(yt_tweet) is None
    assert tweet_to_post(tt_tweet) is None


def test_tweet_to_post_extracts_best_mp4_video_stream() -> None:
    video_media = SimpleNamespace(
        type="video",
        media_url_https="https://pbs.twimg.com/ext_tw_video_thumb/1.jpg",
        streams=[
            SimpleNamespace(
                content_type="application/x-mpegURL",
                url="https://video.twimg.com/pl.m3u8",
                res="",
                bitrate=0,
            ),
            SimpleNamespace(
                content_type="video/mp4",
                url="https://video.twimg.com/low.mp4",
                res="480x270",
                bitrate=256000,
            ),
            SimpleNamespace(
                content_type="video/mp4",
                url="https://video.twimg.com/hd.mp4",
                res="1280x720",
                bitrate=2176000,
            ),
        ],
    )
    tw = _fake_tweet(tid="1004", text="Clip #NMIXX", media=[video_media])
    post = tweet_to_post(tw)
    assert post is not None
    assert len(post.media) == 1
    assert post.media[0].media_type == MediaType.VIDEO
    assert post.media[0].url == "https://video.twimg.com/hd.mp4"
    assert post.media[0].thumbnail_url == "https://pbs.twimg.com/ext_tw_video_thumb/1.jpg"


def test_formatter_renders_x_role_and_multiple_member_roles() -> None:
    tw = _fake_tweet(text="Hi!\n#해원 #설윤")
    post = tweet_to_post(tw)
    assert post is not None
    chunks = format_post_chunks(
        post,
        files=[],
        fallback_links=[],
        ping_role_id="1487397330293624913",
        member_role_ids=["1581666010392436888", "1581666012670070885"],
        translated_text="Xin chào!",
    )
    assert len(chunks) == 1
    assert chunks[0].content == (
        "```\nXin chào!\n```\n\u2800\n"
        "<@&1487397330293624913> <@&1581666010392436888> <@&1581666012670070885>"
    )


def test_formatter_omits_x_account_hashtags() -> None:
    for username in ("NMIXX_official", "JYPJAPAN_NMIXX"):
        tw = _fake_tweet(username=username, text="Hello #NMIXX")
        post = tweet_to_post(tw)
        assert post is not None
        chunks = format_post_chunks(
            post,
            files=[],
            fallback_links=[],
            ping_role_id="1487397330293624913",
            translated_text="Xin chào",
        )
        assert chunks[0].content == "```\nXin chào\n```\n\u2800\n<@&1487397330293624913>"


def test_tweet_to_post_uses_initial_edit_control_id_for_dedupe() -> None:
    edited = _fake_tweet(tid="2002", text="Edited post #NMIXX")
    edited.edit_control = SimpleNamespace(tweet_ids=["1001", "2002"])
    post = tweet_to_post(edited)
    assert post is not None
    assert post.post_id == "1001"
    assert post.url == "https://x.com/WE_NMIXX/status/2002"


def test_next_x_delay_respects_jitter_bounds() -> None:
    delays = [_next_x_delay(600, 120) for _ in range(50)]
    assert all(480.0 <= d <= 720.0 for d in delays)
    assert len(set(delays)) > 1
    assert _next_x_delay(60, 120) >= 60.0
