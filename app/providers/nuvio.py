import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx

from app.config import Settings
from app.db import Database
from app.models import SHARED_MEMBER, Member, ProviderResult, WatchItem, WeeklyEvent, parse_time
from app.providers import gather_members

BASE = "https://api.nuvio.tv"
LIMIT = 1000
HISTORY_ALIASES = {
    "sync_get_watch_history_delta_cursor": "sync_get_watched_items_delta_cursor",
    "sync_pull_watch_history_delta": "sync_pull_watched_items_delta",
}


def identity(row: dict, stream: str) -> str:
    if stream == "progress":
        return str(row["progress_key"])
    return json.dumps([row["content_id"], row.get("season"), row.get("episode")], separators=(",", ":"))


def watch_item(row: dict, stream: str, member: Member) -> dict:
    return WatchItem(id=identity(row, stream), title=row.get("title") or row["content_id"],
                     content_type=row.get("content_type") or "", season=row.get("season"),
                     episode=row.get("episode"), position=row.get("position"), duration=row.get("duration"),
                     watched_at=parse_time(row.get("watched_at") if stream == "history" else row.get("last_watched")),
                     member=member.name, member_color=member.color).model_dump(mode="json")


async def authenticate(client: httpx.AsyncClient, settings: Settings) -> dict[str, str]:
    key = settings.nuvio_api_key.get_secret_value()
    auth = await client.post(f"{BASE}/auth/v1/token", params={"grant_type": "password"},
                             headers={"apikey": key}, json={"email": settings.nuvio_email,
                                                           "password": settings.nuvio_password.get_secret_value()})
    auth.raise_for_status()
    return {"apikey": key, "Authorization": f"Bearer {auth.json()['access_token']}"}


async def fetch_member(client: httpx.AsyncClient, settings: Settings, db: Database, member: Member,
                       headers: dict[str, str]) -> ProviderResult:
    profile = int(member.nuvio_profile_id)
    scope = hashlib.sha256(f"{settings.nuvio_email.casefold()}:{profile}".encode()).hexdigest()[:20]

    async def rpc(name: str, params: dict) -> object:
        response = await client.post(f"{BASE}/rest/v1/rpc/{name}", headers=headers, json=params)
        if response.status_code == 404 and name in HISTORY_ALIASES and response.json().get("code") == "PGRST202":
            response = await client.post(f"{BASE}/rest/v1/rpc/{HISTORY_ALIASES[name]}", headers=headers, json=params)
        response.raise_for_status()
        return response.json()

    stored = ((await db.snapshot("nuvio", member.name)) or {}).get("data", {})
    # A cursor is only valid alongside the snapshot (and account/profile) it was built from.
    if stored.get("scope") != scope:
        stored = {}
    states = {}
    events = []
    cursors = {}
    now = datetime.now(UTC)
    for stream in ("history", "progress"):
        cursor_name = f"nuvio_{stream}_{profile}"
        cursor = await db.cursor(cursor_name) if stored else None
        state = {item["id"]: item for item in stored.get(stream, [])}

        def apply(row: dict) -> None:
            item_id = identity(row, stream)
            operation = row.get("operation", "upsert")
            if operation == "delete":
                state.pop(item_id, None)
                return
            if operation != "upsert":
                raise ValueError(f"Unknown Nuvio {stream} operation: {operation}")
            item = watch_item(row, stream, member)
            state[item_id] = item
            timestamp = parse_time(item["watched_at"])
            if stream == "history" and timestamp and now - timedelta(days=7) <= timestamp <= now:
                event_key = hashlib.sha256(f"{scope}:{item_id}:{timestamp.isoformat()}".encode()).hexdigest()
                has_episode = item["season"] is not None and item["episode"] is not None
                events.append(WeeklyEvent(
                    key=f"nuvio:history:{event_key}", provider="nuvio", kind="watched", timestamp=timestamp,
                    title=item["title"], member=member.name, member_color=member.color,
                    detail=f"S{item['season']:02}E{item['episode']:02}" if has_episode else item["content_type"]))

        if cursor is None:
            cursor = int(await rpc(f"sync_get_watch_{stream}_delta_cursor", {"p_profile_id": profile}))
            if stream == "history":
                page = 1
                while True:
                    rows = await rpc("sync_pull_watched_items", {"p_profile_id": profile, "p_page": page, "p_page_size": 500})
                    if not isinstance(rows, list):
                        raise ValueError("Nuvio history snapshot must be an array")
                    for row in rows:
                        apply(row)
                    if len(rows) < 500:
                        break
                    page += 1
            else:
                rows = await rpc("sync_pull_watch_progress", {"p_profile_id": profile, "p_limit": 200})
                if not isinstance(rows, list):
                    raise ValueError("Nuvio progress snapshot must be an array")
                for row in rows:
                    apply(row)
        while True:
            rows = await rpc(f"sync_pull_watch_{stream}_delta",
                             {"p_profile_id": profile, "p_since_event_id": cursor, "p_limit": LIMIT})
            if not isinstance(rows, list):
                raise ValueError(f"Nuvio {stream} delta must be an array")
            previous = cursor
            for row in sorted(rows, key=lambda x: int(x["event_id"])):
                event_id = int(row["event_id"])
                if event_id <= cursor:
                    raise ValueError("Nuvio delta returned a non-increasing event ID")
                apply(row)
                cursor = event_id
            if len(rows) < LIMIT:
                break
            if cursor == previous:
                raise ValueError("Nuvio delta cursor did not advance")
        cursors[cursor_name] = cursor
        states[stream] = sorted(state.values(), key=lambda item: item["watched_at"] or "", reverse=True)
    return ProviderResult(member=member.name, snapshot={"scope": scope, **states}, events=events, cursors=cursors)


async def fetch(client: httpx.AsyncClient, settings: Settings, db: Database,
                member: Member | None = None) -> ProviderResult:
    """Sync one member; without one, the profile from ``settings.nuvio_profile_id`` is used."""
    member = member or Member(name=SHARED_MEMBER, nuvio_profile_id=str(settings.nuvio_profile_id))
    return await fetch_member(client, settings, db, member, await authenticate(client, settings))


async def fetch_members(client: httpx.AsyncClient, settings: Settings, db: Database,
                        members: list[Member]) -> tuple[list[ProviderResult], list[str]]:
    """Authenticate once with the shared account, then sync each member's profile."""
    eligible = [m for m in members if m.nuvio_profile_id is not None]
    if not eligible:
        return [], []
    headers = await authenticate(client, settings)
    return await gather_members(eligible, lambda m: fetch_member(client, settings, db, m, headers))
