"""Platform-agnostic post and media models."""

from enum import StrEnum

from pydantic import BaseModel, Field


class MediaType(StrEnum):
    IMAGE = "image"
    VIDEO = "video"
    AUDIO = "audio"


class MediaItem(BaseModel):
    media_type: MediaType
    url: str | None = None
    thumbnail_url: str | None = None
    hls_url: str | None = None
    mime: str | None = None
    duration: float | None = None
    filename_hint: str | None = None


class Post(BaseModel):
    source: str
    post_id: str
    author: str
    author_code: str | None = None
    member_codes: list[str] = Field(default_factory=list)
    text: str
    url: str
    published_at: str
    is_premium: bool = False
    media: list[MediaItem] = Field(default_factory=list)
