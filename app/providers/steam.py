import logging
from datetime import UTC, datetime

import httpx

from app.db import Database
from app.models import Game, Member, ProviderResult, WeeklyEvent
from app.providers import gather_members

URL = "https://api.steampowered.com/IPlayerService/GetRecentlyPlayedGames/v1/"
CDN = "https://cdn.cloudflare.steamstatic.com/steam/apps"

# Steam only accepts the API key as a query parameter, and httpx logs request URLs at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)


def duration(minutes: int) -> str:
    return f"{minutes} min" if minutes < 60 else f"{minutes / 60:.1f} h"


async def fetch_member(client: httpx.AsyncClient, api_key: str, db: Database, member: Member) -> ProviderResult:
    steam_id = member.steam_id
    try:
        response = await client.get(URL, params={"key": api_key, "steamid": steam_id, "count": 0})
        response.raise_for_status()
        games = response.json().get("response", {}).get("games") or []
    except httpx.HTTPError as exc:
        # The request URL carries the API key, so never let it reach logs or the UI.
        status = getattr(getattr(exc, "response", None), "status_code", "")
        raise RuntimeError(f"Steam request failed: {type(exc).__name__} {status}".strip()) from None

    stored = ((await db.snapshot("steam", member.name)) or {}).get("data", {})
    # Steam reports lifetime playtime, so daily activity is derived from changes between polls.
    first_sync = not stored
    previous = stored.get("totals", {})
    today = datetime.now(UTC).date().isoformat()
    baselines = {k: v for k, v in stored.get("day", {}).items() if v.get("date") == today}
    totals: dict[str, int] = {}
    items = []
    events = []
    now = datetime.now(UTC)
    for game in games:
        app_id = str(int(game["appid"]))
        forever = int(game.get("playtime_forever", 0))
        recent = int(game.get("playtime_2weeks", 0))
        totals[app_id] = forever
        items.append(Game(
            id=app_id, title=game.get("name") or f"App {app_id}", playtime_2weeks=recent, playtime_forever=forever,
            cover_url=f"{CDN}/{app_id}/library_600x900.jpg", fallback_cover_url=f"{CDN}/{app_id}/header.jpg",
            member=member.name, member_color=member.color).model_dump(mode="json"))
        if first_sync:
            continue
        # A game missing from the last poll had no playtime in the past two weeks, so all of it is new.
        before = previous.get(app_id, forever - recent)
        if forever > before:
            start = baselines.get(app_id, {}).get("start", before)
            baselines[app_id] = {"date": today, "start": start}
            events.append(WeeklyEvent(
                key=f"steam:{steam_id}:{app_id}:{today}", provider="steam", kind="played", timestamp=now,
                title=items[-1]["title"], detail=f"{duration(forever - start)} played",
                member=member.name, member_color=member.color))
    items.sort(key=lambda g: g["playtime_2weeks"], reverse=True)
    return ProviderResult(member=member.name, events=events,
                          snapshot={"games": items, "totals": totals, "day": baselines})


async def fetch_members(client: httpx.AsyncClient, api_key: str, db: Database,
                        members: list[Member]) -> tuple[list[ProviderResult], list[str]]:
    return await gather_members([m for m in members if m.steam_id],
                                lambda member: fetch_member(client, api_key, db, member))
