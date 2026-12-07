import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.models import Member, ProviderResult, WeeklyEvent, normalize_title
from app.providers import discover


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.sqlite3"))
    await database.initialize()
    return database


def event(key, member, kind, title, minutes, detail="", color="#111111"):
    return WeeklyEvent(key=key, provider="hardcover" if kind == "finished" else "nuvio", kind=kind, title=title,
                       member=member, member_color=color, detail=detail,
                       timestamp=datetime.now(UTC) - timedelta(minutes=minutes))


async def seed_db(db):
    await db.upsert_member(Member(name="Marc", color="#aa0000"))
    await db.upsert_member(Member(name="Partner", color="#00aa00"))
    events = [event("1", "Marc", "finished", "Dune", 1, color="#aa0000"),
              event("2", "Partner", "watched", "Alien", 2, "movie", "#00aa00"),
              event("3", "Marc", "watched", "Severance", 3, "S01E02", "#aa0000"),
              event("4", "Partner", "finished", "Emma", 4, color="#00aa00"),
              event("5", "Marc", "finished", "Neuromancer", 5, color="#aa0000")]
    for member in ("Marc", "Partner"):
        await db.save_result("hardcover", ProviderResult(
            member=member, snapshot={"currently_reading": [], "recent_finishes": []},
            events=[e for e in events if e.member == member and e.provider == "hardcover"]))
        await db.save_result("nuvio", ProviderResult(
            member=member, snapshot={"history": [], "progress": []},
            events=[e for e in events if e.member == member and e.provider == "nuvio"]))


def make_handler(calls):
    def handler(request):
        params = request.url.params
        calls.append(request.url)
        if request.url.host == "tastedive.com":
            assert params["k"] == "tdkey" and params["info"] == "1" and params["limit"] == "15"
            return httpx.Response(200, json={"similar": {"results": [
                {"name": "Hyperion", "type": "book", "wTeaser": "Space opera"},
                {"name": "Blade Runner", "type": "movie", "wTeaser": "Noir sci-fi"},
                {"name": "Song", "type": "music"},
            ]}})
        if request.url.path.endswith("/search/movie") or request.url.path.endswith("/search/tv"):
            assert params["api_key"] == "tmkey"
            return httpx.Response(200, json={"results": [{"id": 7}]})
        if request.url.path.endswith("/recommendations"):
            return httpx.Response(200, json={"results": [
                {"title": "Predator", "name": None, "overview": "Hunt", "poster_path": "/p.jpg"},
                {"name": "Dark", "overview": "", "poster_path": None}]})
        raise AssertionError(request.url)
    return handler


def settings(**kw):
    return Settings(_env_file=None, **kw)


def test_normalize_title():
    assert normalize_title("  The  Dune: Part-One! ") == "the dune part one"


async def test_seed_selection_scoped_by_member(db):
    await seed_db(db)
    events = (await db.digest()).events
    everyone = discover.pick_seeds(events, None)
    assert [e.title for e, _ in everyone] == ["Dune", "Alien", "Severance"]
    assert [m for _, m in everyone] == ["book", "movie", "show"]
    marc = discover.pick_seeds(events, "Marc")
    assert {e.member for e, _ in marc} == {"Marc"} and len(marc) == 3
    assert [e.title for e, _ in discover.pick_seeds(events, "Partner")] == ["Alien", "Emma"]


async def test_recommendations_dedup_against_local_state(db):
    await seed_db(db)
    await db.save_result("nuvio", ProviderResult(member="Marc", snapshot={
        "history": [{"id": "x", "title": "blade  runner"}], "progress": []}))
    await db.save_result("komga", ProviderResult(member="", snapshot={
        "new_by_series": {"Hyperion!": []}, "on_deck": []}))
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        marc = await discover.recommendations(client, settings(tastedive_api_key="tdkey", tmdb_api_key="tmkey"),
                                              db, "Marc")
    titles = {(r.seed_title, r.title) for r in marc}
    assert ("Dune", "Hyperion") not in titles  # shared Komga series already in library
    assert all(r.title != "Blade Runner" for r in marc if r.member == "Marc")  # Marc watched it
    assert all(r.title != "Song" for r in marc)
    assert {r.member for r in marc} == {"Marc"} and {r.member_color for r in marc} == {"#aa0000"}
    predator = next(r for r in marc if r.title == "Predator")
    assert predator.poster_url == "https://image.tmdb.org/t/p/w500/p.jpg" and predator.source_api == "tmdb"
    assert predator.seed_title == "Severance"
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        partner = await discover.recommendations(client, settings(tastedive_api_key="tdkey"), db, "Partner")
    # Partner hasn't watched Blade Runner, so it is suggested for them.
    assert any(r.title == "Blade Runner" and r.member == "Partner" for r in partner)


async def test_tastedive_query_shape_and_cache(db):
    await seed_db(db)
    calls = []
    cfg = settings(tastedive_api_key="tdkey")
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        await discover.recommendations(client, cfg, db, "Marc", "movie")
        first = len(calls)
        await discover.recommendations(client, cfg, db, "Marc", "movie")
    assert len(calls) == first  # second call served from the 24h cache
    params = calls[0].params
    assert params["q"] == "book:Dune" and params["type"] == "movie"
    await db.cache_get("x", timedelta(hours=1))
    # Expired entries are refetched.
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        import aiosqlite
        async with aiosqlite.connect(db.path) as raw:
            await raw.execute("UPDATE discovery_cache SET fetched_at = ?",
                              ((datetime.now(UTC) - timedelta(hours=25)).isoformat(),))
            await raw.commit()
        await discover.recommendations(client, cfg, db, "Marc", "movie")
    assert len(calls) == first * 2


async def test_cross_media_omits_type(db):
    await seed_db(db)
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        await discover.recommendations(client, settings(tastedive_api_key="tdkey"), db, "Marc")
    assert all("type" not in c.params for c in calls)


async def test_fallback_with_only_tmdb(db):
    await seed_db(db)
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        result = await discover.recommendations(client, settings(tmdb_api_key="tmkey"), db, None)
    assert {r.source_api for r in result} == {"tmdb"}
    assert all(c.host == "api.themoviedb.org" for c in calls)  # book seeds are skipped, no TasteDive


async def test_fallback_with_only_tastedive_and_no_keys(db):
    await seed_db(db)
    calls = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler(calls))) as client:
        td = await discover.recommendations(client, settings(tastedive_api_key="tdkey"), db, None)
        none = await discover.recommendations(client, settings(), db, None)
    assert {r.source_api for r in td} == {"tastedive"} and none == []


async def test_failing_source_does_not_hide_the_other(db, caplog):
    await seed_db(db)

    def handler(request):
        if request.url.host == "tastedive.com":
            return httpx.Response(429)
        return make_handler([])(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover.recommendations(
            client, settings(tastedive_api_key="tdkey", tmdb_api_key="tmkey"), db, "Marc")
    assert result and {r.source_api for r in result} == {"tmdb"}
    assert "tdkey" not in caplog.text and "tmkey" not in caplog.text


def test_api_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite3"))
    monkeypatch.delenv("HARDCOVER_TOKEN", raising=False)
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as client:
        assert client.get("/api/discover").json() == []
        assert client.get("/api/discover?medium=game").status_code == 400
        client.post("/settings", data={"csrf": app.state.csrf, "tmdb_api_key": "tmkey"}, follow_redirects=False)
        assert app.state.service.settings.tmdb_api_key.get_secret_value() == "tmkey"
        assert "tmkey" not in client.get("/settings").text
        assert "Recommended next" in client.get("/").text
    get_settings.cache_clear()
