import logging
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import Database
from app.models import Digest, Member, WeeklyEvent
from app.notifier import format_digest
from app.providers import steam
from app.scheduler import Service

STEAM_ID = "76561198000000001"


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.sqlite3"))
    await database.initialize()
    return database


def games_handler(state, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request.url)
        assert request.url.params["key"] == "steamkey" and request.url.params["steamid"] == STEAM_ID
        return httpx.Response(200, json={"response": {"total_count": len(state["games"]), "games": state["games"]}})
    return handler


async def poll(db, state, member, seen=None):
    async with httpx.AsyncClient(transport=httpx.MockTransport(games_handler(state, seen))) as client:
        results, failed = await steam.fetch_members(client, "steamkey", db, [member, Member(name="NoSteam")])
    assert failed == []
    for result in results:
        await db.save_result("steam", result)
    return results


async def test_steam_snapshot_and_daily_playtime_events(db):
    member = Member(name="Marc", color="#aa0000", steam_id=STEAM_ID)
    state = {"games": [{"appid": 10, "name": "Portal", "playtime_2weeks": 30, "playtime_forever": 100},
                       {"appid": 20, "name": "Half-Life", "playtime_2weeks": 90, "playtime_forever": 500}]}
    first = await poll(db, state, member)
    assert len(first) == 1 and first[0].events == []  # first sync only records a baseline
    games = first[0].snapshot["games"]
    assert [g["title"] for g in games] == ["Half-Life", "Portal"]  # most played recently first
    assert games[0]["member"] == "Marc" and games[0]["member_color"] == "#aa0000"
    assert games[1]["cover_url"].endswith("/10/library_600x900.jpg")

    state["games"][0]["playtime_forever"] = 115  # +15 minutes
    again = await poll(db, state, member)
    assert [e.detail for e in again[0].events] == ["15 min played"]
    state["games"][0]["playtime_forever"] = 160  # more play the same day extends the same event
    await poll(db, state, member)
    events = (await db.digest()).events
    assert len(events) == 1
    assert events[0].title == "Portal" and events[0].kind == "played" and events[0].detail == "1.0 h played"
    assert events[0].member == "Marc"
    # An unchanged poll adds nothing.
    assert (await poll(db, state, member))[0].events == []
    assert len((await db.digest()).events) == 1


async def test_steam_new_game_in_recent_list_counts_from_two_week_total(db):
    member = Member(name="Marc", steam_id=STEAM_ID)
    state = {"games": [{"appid": 10, "name": "Portal", "playtime_2weeks": 30, "playtime_forever": 100}]}
    await poll(db, state, member)
    state["games"].append({"appid": 30, "name": "Hades", "playtime_2weeks": 45, "playtime_forever": 45})
    result = await poll(db, state, member)
    assert [(e.title, e.detail) for e in result[0].events] == [("Hades", "45 min played")]


async def test_steam_private_profile_and_error_do_not_leak_key(db, caplog):
    member = Member(name="Marc", steam_id=STEAM_ID)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"response": {}}))) as client:
        results, failed = await steam.fetch_members(client, "steamkey", db, [member])
    assert results[0].snapshot["games"] == [] and failed == []

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(403))) as client:
        with caplog.at_level(logging.DEBUG):
            results, failed = await steam.fetch_members(client, "steamkey", db, [member])
    assert results == [] and failed == ["Marc"]
    assert "steamkey" not in caplog.text and "403" in caplog.text


async def test_service_enablement_requires_key_and_steam_id(db):
    async with httpx.AsyncClient() as client:
        members = [Member(name="A", steam_id=STEAM_ID)]
        assert not Service(Settings(_env_file=None), db, client, members).status["steam"]["enabled"]
        assert not Service(Settings(_env_file=None, steam_api_key="k"), db, client,
                           [Member(name="A")]).status["steam"]["enabled"]
        assert Service(Settings(_env_file=None, steam_api_key="k"), db, client, members).status["steam"]["enabled"]


async def test_member_steam_id_persists_and_resets_snapshot(db):
    created = await db.upsert_member(Member(name="Marc", steam_id=STEAM_ID))
    await poll(db, {"games": []}, created)
    assert await db.snapshot("steam", "Marc")
    kept = await db.upsert_member(Member(id=created.id, name="Marc", steam_id=STEAM_ID))
    assert kept.steam_id == STEAM_ID and await db.snapshot("steam", "Marc")
    changed = await db.upsert_member(Member(id=created.id, name="Marc", steam_id="76561198000000002"))
    assert changed.steam_id == "76561198000000002" and await db.snapshot("steam", "Marc") is None
    assert (await db.get_members())[0].steam_id == "76561198000000002"


def test_digest_includes_played_section():
    now = datetime.now(UTC)
    digest = Digest(start=now, end=now, members=["Marc"], events=[
        WeeklyEvent(key="1", provider="steam", kind="played", title="Portal", detail="2.0 h played",
                    timestamp=now, member="Marc")])
    text = format_digest(digest)
    assert "### Played" in text and "- Portal — 2.0 h played" in text and "1 games played" in text


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite3"))
    monkeypatch.delenv("HARDCOVER_TOKEN", raising=False)
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def test_steam_settings_and_dashboard(client):
    csrf = client.app.state.csrf
    assert client.post("/settings/members", data={"csrf": csrf, "name": "X", "steam_id": "vanityname"}
                       ).status_code == 400
    ok = client.post("/settings/members", data={"csrf": csrf, "name": "Marc", "color": "#3b82f6",
                                                "steam_id": STEAM_ID}, follow_redirects=False)
    assert ok.status_code == 303
    assert "Recently played" not in client.get("/").text  # no API key yet
    client.post("/settings", data={"csrf": csrf, "steam_api_key": "steamkey"}, follow_redirects=False)
    page = client.get("/").text
    assert "Recently played" in page and "Games played" in page
    settings_page = client.get("/settings").text
    assert STEAM_ID in settings_page and "steamkey" not in settings_page

    from app.models import ProviderResult
    client.portal.call(client.app.state.db.save_result, "steam", ProviderResult(member="Marc", snapshot={"games": [{
        "id": "10", "title": "<b>Portal</b>", "playtime_2weeks": 90, "playtime_forever": 100,
        "cover_url": "https://cdn.cloudflare.steamstatic.com/steam/apps/10/library_600x900.jpg",
        "fallback_cover_url": "https://cdn.cloudflare.steamstatic.com/steam/apps/10/header.jpg",
        "member": "Marc", "member_color": "#3b82f6"}]}))
    page = client.get("/").text
    assert "&lt;b&gt;Portal" in page and "1.5 h in the last 2 weeks" in page
    assert 'data-kind="game"' in page and "library_600x900.jpg" in page
