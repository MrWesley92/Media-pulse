import logging
from datetime import UTC, datetime, timedelta

import httpx

from app.models import SHARED_MEMBER, Comic, Member, ProviderResult, WeeklyEvent, parse_time
from app.providers import gather_members

logger = logging.getLogger(__name__)


async def _pages(client: httpx.AsyncClient, base_url: str, api_key: str, endpoint: str) -> list[dict]:
    result = []
    page = 0
    while True:
        response = await client.get(f"{base_url.rstrip('/')}/api/v1/books/{endpoint}",
                                    headers={"X-API-Key": api_key}, params={"page": page, "size": 100})
        response.raise_for_status()
        payload = response.json()
        result.extend(payload["content"])
        if payload["last"]:
            return result
        if not payload["content"]:
            raise ValueError(f"Komga {endpoint} returned an empty non-final page")
        page += 1


def _comic(row: dict, name: str = "", color: str = "") -> Comic:
    return Comic(id=str(row["id"]), title=row.get("metadata", {}).get("title") or row["name"],
                 series=row.get("seriesTitle") or "Unknown series", added_at=parse_time(row.get("created")),
                 member=name, member_color=color)


def _on_deck(rows: list[dict], name: str = "", color: str = "") -> list[dict]:
    return [_comic(row, name, color).model_dump(mode="json") for row in rows
            if not (row.get("readProgress") or {}).get("completed", False)]


async def _read_events(client: httpx.AsyncClient, base_url: str, api_key: str,
                       name: str = "", color: str = "") -> list[WeeklyEvent]:
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=7)
    events = []
    page = 0
    while True:
        response = await client.get(
            f"{base_url.rstrip('/')}/api/v1/books", headers={"X-API-Key": api_key},
            params={"read_status": "READ", "sort": "readProgress.readDate,desc", "page": page, "size": 100})
        response.raise_for_status()
        payload = response.json()
        older = False
        for row in payload["content"]:
            progress = row.get("readProgress") or {}
            read_at = parse_time(progress.get("readDate"))
            if not progress.get("completed") or read_at is None:
                continue
            if read_at < cutoff:
                older = True
                continue
            if read_at <= now:
                item = _comic(row, name, color)
                events.append(WeeklyEvent(
                    key=f"komga:read:{base_url.rstrip('/')}:{item.id}:{read_at.isoformat()}",
                    provider="komga", kind="chapter_read", timestamp=read_at, title=item.title,
                    detail=f"Chapter read - {item.series}", member=name, member_color=color))
        if payload["last"] or older:
            return events
        if not payload["content"]:
            raise ValueError("Komga read history returned an empty non-final page")
        page += 1


async def fetch(client: httpx.AsyncClient, base_url: str, api_key: str) -> ProviderResult:
    """The shared household feed: recent additions plus the global key's On Deck."""
    latest = await _pages(client, base_url, api_key, "latest")
    deck = await _pages(client, base_url, api_key, "ondeck")
    read_events = await _read_events(client, base_url, api_key)
    now = datetime.now(UTC)
    grouped: dict[str, list[dict]] = {}
    events = []
    for row in latest:
        item = _comic(row)
        if item.added_at and now - timedelta(days=7) <= item.added_at <= now:
            grouped.setdefault(item.series, []).append(item.model_dump(mode="json"))
            events.append(WeeklyEvent(key=f"komga:{base_url.rstrip('/')}:{item.id}", provider="komga",
                                      kind="added", timestamp=item.added_at, title=item.title, detail=item.series))
    return ProviderResult(snapshot={"new_by_series": grouped, "on_deck": _on_deck(deck)},
                          events=events + read_events)


async def fetch_on_deck(client: httpx.AsyncClient, base_url: str, api_key: str, member: Member) -> ProviderResult:
    """A member's own On Deck, fetched with their personal API key."""
    deck = await _pages(client, base_url, api_key, "ondeck")
    events = await _read_events(client, base_url, api_key, member.name, member.color)
    return ProviderResult(member=member.name, snapshot={"on_deck": _on_deck(deck, member.name, member.color)},
                          events=events)


async def fetch_all(client: httpx.AsyncClient, base_url: str, api_key: str,
                    members: list[Member]) -> tuple[list[ProviderResult], list[str]]:
    results: list[ProviderResult] = []
    failed: list[str] = []
    if api_key:
        try:
            shared = await fetch(client, base_url, api_key)
            if any(member.komga_api_key == api_key for member in members):
                shared.events = [event for event in shared.events if event.kind != "chapter_read"]
            results.append(shared)
        except Exception:
            logger.exception("Shared Komga feed failed")
            failed.append(SHARED_MEMBER)
    more, more_failed = await gather_members([m for m in members if m.komga_api_key],
                                             lambda m: fetch_on_deck(client, base_url, m.komga_api_key, m))
    return results + more, failed + more_failed
