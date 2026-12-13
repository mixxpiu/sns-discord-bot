"""Tests for FANS auth rotation, 401 expiry handling, and GraphQL catch-up."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import jwt
import pytest
import respx

from sns_bot.config import Settings
from sns_bot.sources.fans.auth import REFRESH_URL, FansAuthExpiredError, FansAuthManager
from sns_bot.sources.fans.client import GRAPHQL_URL, FansClient
from sns_bot.storage.db import Database


def _make_jwt(exp_delta_seconds: int) -> str:
    exp = int((datetime.now(UTC) + timedelta(seconds=exp_delta_seconds)).timestamp())
    return jwt.encode({"sub": "1", "exp": exp}, "secret", algorithm="HS256")


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        discord_bot_token="test_token_1234567890",
        fans_target_channels="111,222",
        db_path=tmp_path / "bot.db",
        log_dir=tmp_path / "logs",
    )


@respx.mock
def test_fans_auth_proactive_refresh_rotates_atomically(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    settings = _make_settings(tmp_path)
    auth = FansAuthManager(db, settings)

    old_tok = _make_jwt(1800)  # 30 mins remaining <= 2h threshold
    new_tok = _make_jwt(86400)
    auth.bootstrap(old_tok, "ref_old", "uuid-1")

    respx.post(REFRESH_URL).mock(
        return_value=httpx.Response(
            200,
            json={"accessToken": new_tok, "refreshToken": "ref_new"},
        )
    )

    with httpx.Client() as client:
        tok = auth.get_valid_access_token(client)

    assert tok == new_tok
    saved = db.get_auth_session("fans")
    assert saved is not None
    assert saved.refresh_token == "ref_new"
    assert saved.status == "ACTIVE"
    db.close()


@respx.mock
def test_fans_auth_401_marks_expired_and_raises(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    settings = _make_settings(tmp_path)
    auth = FansAuthManager(db, settings)

    old_tok = _make_jwt(600)
    auth.bootstrap(old_tok, "ref_old", "uuid-1")

    respx.post(REFRESH_URL).mock(return_value=httpx.Response(401, json={"error": "unauthorized"}))

    with httpx.Client() as client:
        with pytest.raises(FansAuthExpiredError):
            auth.get_valid_access_token(client)

    saved = db.get_auth_session("fans")
    assert saved is not None
    assert saved.status == "EXPIRED"
    db.close()


@respx.mock
def test_fans_client_catchup_pagination_stops_at_known(tmp_path: Path) -> None:
    db = Database(tmp_path / "bot.db")
    settings = _make_settings(tmp_path)
    auth = FansAuthManager(db, settings)
    auth.bootstrap(_make_jwt(86400), "ref_1", "uuid-1")

    page1 = {
        "data": {
            "posts": {
                "objects": [
                    {
                        "id": "3",
                        "slug": "p3",
                        "body": "post 3",
                        "firstActivatedAt": "2026-12-13T12:00:00+00:00",
                        "member": {"nickname": "HAEWON"},
                        "premium": None,
                        "attachments": [],
                    }
                ],
                "page": {"endCursor": "cursor_1", "hasNext": True},
            }
        }
    }
    page2 = {
        "data": {
            "posts": {
                "objects": [
                    {
                        "id": "2",
                        "slug": "p2",
                        "body": "post 2",
                        "firstActivatedAt": "2026-12-13T11:00:00+00:00",
                        "member": {"nickname": "SULLYOON"},
                        "premium": {"id": "1", "code": "p", "name": "NSWERS"},
                        "attachments": [
                            {"__typename": "Image", "url": "https://img.app.fans/a.jpg"}
                        ],
                    },
                    {
                        "id": "1",
                        "slug": "p1",
                        "body": "known post",
                        "firstActivatedAt": "2026-12-13T10:00:00+00:00",
                        "member": {"nickname": "LILY"},
                        "premium": None,
                        "attachments": [],
                    },
                ],
                "page": {"endCursor": "cursor_2", "hasNext": True},
            }
        }
    }

    route = respx.post(GRAPHQL_URL).mock(
        side_effect=[
            httpx.Response(200, json=page1),
            httpx.Response(200, json=page2),
        ]
    )

    with httpx.Client() as client:
        fans = FansClient(settings, auth, client)
        posts = fans.fetch_posts(is_known_post=lambda pid: pid == "1", first=1, max_pages=5)

    assert route.call_count == 2
    assert [p.post_id for p in posts] == ["3", "2", "1"]
    assert posts[1].is_premium is True
    assert posts[1].media == []  # premium posts strip media
    db.close()
