import re
from datetime import UTC, date, datetime, time
from typing import Literal

from pydantic import BaseModel, Field

# Items from the shared Komga feed have no owner; they are labelled with this name.
SHARED_MEMBER = "Household"
SHARED_COLOR = "#6b7280"
DEFAULT_COLOR = "#3b82f6"


class Member(BaseModel):
    """A household member.

    For secrets, ``None`` means "keep the stored value" on update and an empty
    string means "clear it".
    """

    id: int | None = None
    name: str
    color: str = DEFAULT_COLOR
    hardcover_token: str | None = Field(default=None, repr=False)
    nuvio_profile_id: str | None = None
    komga_api_key: str | None = Field(default=None, repr=False)
    steam_id: str | None = None


class Book(BaseModel):
    id: str
    title: str
    author: str = ""
    pages: int | None = None
    progress_pages: int | None = None
    progress_percent: float | None = None
    finished_at: datetime | None = None
    cover_url: str | None = None
    member: str = ""
    member_color: str = ""


class Comic(BaseModel):
    id: str
    title: str
    series: str
    added_at: datetime | None = None
    member: str = ""
    member_color: str = ""


class Game(BaseModel):
    id: str
    title: str
    playtime_2weeks: int = 0
    playtime_forever: int = 0
    cover_url: str | None = None
    fallback_cover_url: str | None = None
    member: str = ""
    member_color: str = ""


class WatchItem(BaseModel):
    id: str
    title: str
    content_type: str = ""
    season: int | None = None
    episode: int | None = None
    position: int | None = None
    duration: int | None = None
    watched_at: datetime | None = None
    member: str = ""
    member_color: str = ""


class WeeklyEvent(BaseModel):
    key: str
    provider: Literal["hardcover", "komga", "nuvio", "steam"]
    kind: str
    timestamp: datetime
    title: str
    detail: str = ""
    member: str = ""
    member_color: str = ""


ActivityEvent = WeeklyEvent


class ProviderResult(BaseModel):
    # Snapshots are cached per (provider, member); an empty member is the shared feed.
    member: str = ""
    snapshot: dict = Field(default_factory=dict)
    events: list[WeeklyEvent] = Field(default_factory=list)
    cursors: dict[str, int] = Field(default_factory=dict)


class Digest(BaseModel):
    start: datetime
    end: datetime
    events: list[WeeklyEvent] = Field(default_factory=list)
    members: list[str] = Field(default_factory=list)


def normalize_title(value: str) -> str:
    """Case-insensitive, punctuation-insensitive form used for title matching."""
    return " ".join(re.sub(r"[\W_]+", " ", value.casefold()).split())


class Recommendation(BaseModel):
    seed_title: str
    member: str
    member_color: str
    title: str
    medium: Literal["book", "movie", "show"]
    description: str = ""
    poster_url: str | None = None
    source_api: Literal["tastedive", "tmdb", "hardcover"]


def parse_time(value: object) -> datetime | None:
    """Normalize API dates, epoch milliseconds, and naive timestamps to UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, UTC)
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min)
    elif isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise ValueError(f"Unsupported timestamp type: {type(value).__name__}")
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
