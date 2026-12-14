"""End-to-end integration tests for baseline, multi-target delivery, and retry recovery."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import respx

from sns_bot.config import Settings
from sns_bot.discord.client import DISCORD_API_BASE, DiscordClient
from sns_bot.runner import run_source_cycle
from sns_bot.sources.fans.auth import FansAuthManager
from sns_bot.sources.fans.client import GRAPHQL_URL, FansClient
from sns_bot.storage.db import Database


def _make_jwt() -> str:
    exp = int((datetime.now(UTC) + timedelta(hours=12)).timestamp())
    return jwt.encode({"sub": "1", "exp": exp}, "secret", algorithm="HS256")


@respx.mock
def test_end_to_end_baseline_then_partial_failure_then_retry(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        discord_bot_token="test_token_1234567890",
        fans_target_channels="111,222",
        retry_base_seconds=0,  # immediate retry in test
        db_path=tmp_path / "bot.db",
        log_dir=tmp_path / "logs",
    )
    db = Database(settings.db_path)
    auth = FansAuthManager(db, settings)
    auth.bootstrap(_make_jwt(), "ref_1", "uuid-1")

    baseline_resp = {
        "data": {
            "posts": {
                "objects": [
                    {
                        "id": "10",
                        "slug": "old",
                        "body": "old post",
                        "firstActivatedAt": "2026-12-13T09:00:00+00:00",
                        "member": {"nickname": "KYUJIN"},
                        "premium": None,
                        "attachments": [],
                    }
                ],
                "page": {"endCursor": "c1", "hasNext": False},
            }
        }
    }
    new_post_resp = {
        "data": {
            "posts": {
                "objects": [
                    {
                        "id": "11",
                        "slug": "new",
                        "body": "new post",
                        "firstActivatedAt": "2026-12-13T10:00:00+00:00",
                        "member": {"nickname": "HAEWON"},
                        "premium": None,
                        "attachments": [],
                    },
                    baseline_resp["data"]["posts"]["objects"][0],
                ],
                "page": {"endCursor": "c2", "hasNext": False},
            }
        }
    }

    respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(200, json=baseline_resp),
            httpx.Response(200, json=new_post_resp),
            httpx.Response(200, json=new_post_resp),
            httpx.Response(200, json=new_post_resp),
        ]
    )

    chan1 = respx.post(f"{DISCORD_API_BASE}/channels/111/messages").mock(
        return_value=httpx.Response(200, json={"id": "m1"})
    )
    # Channel 222 fails on cycle 2 (403), succeeds on cycle 3
    chan2 = respx.post(f"{DISCORD_API_BASE}/channels/222/messages").mock(
        side_effect=[
            httpx.Response(403, json={"message": "Missing Permissions"}),
            httpx.Response(200, json={"id": "m2"}),
        ]
    )

    with httpx.Client() as http:
        fans = FansClient(settings, auth, http)
        dc = DiscordClient(settings.discord_bot_token, http)

        # Cycle 1: baseline only, 0 Discord messages
        s1 = run_source_cycle(fans, db, dc, settings.fans_target_channel_ids, http, settings)
        assert s1.baseline_created is True
        assert s1.sent_count == 0
        assert chan1.call_count == 0
        assert chan2.call_count == 0

        # Cycle 2: post 11 sent to 111, fails on 222 -> enqueued
        s2 = run_source_cycle(fans, db, dc, settings.fans_target_channel_ids, http, settings)
        assert s2.sent_count == 1
        assert s2.failed_count == 1
        assert db.is_posted("fans", "11", "111") is True
        assert db.is_posted("fans", "11", "222") is False

        # Cycle 3: retry succeeds for 222, 111 is NOT duplicated
        s3 = run_source_cycle(fans, db, dc, settings.fans_target_channel_ids, http, settings)
        assert s3.retried_count == 1
        assert s3.sent_count == 0
        assert chan1.call_count == 1
        assert chan2.call_count == 2
        assert db.is_posted("fans", "11", "222") is True

        # Cycle 4: switching to new target channels does NOT backfill old known posts
        chan3 = respx.post(f"{DISCORD_API_BASE}/channels/333/messages").mock(
            return_value=httpx.Response(200, json={"id": "m3"})
        )
        s4 = run_source_cycle(fans, db, dc, ["333"], http, settings)
        assert s4.sent_count == 0
        assert chan3.call_count == 0

    db.close()
