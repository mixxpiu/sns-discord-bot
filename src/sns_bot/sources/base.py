"""Base protocol for SNS source adapters."""

from collections.abc import Callable
from typing import Protocol

from sns_bot.models import Post


class SourceAdapter(Protocol):
    """Interface implemented by each SNS platform source (fans, youtube, x, ...)."""

    name: str

    def fetch_posts(
        self,
        is_known_post: Callable[[str], bool] | None = None,
    ) -> list[Post]:
        """Fetch latest posts, optionally paginating until a known post is reached."""
        ...
