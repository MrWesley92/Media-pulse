import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.models import Member, ProviderResult, WeeklyEvent, normalize_title
from app.providers import discover, hardcover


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


async def test_hardcover_full_history_ranking_filtering_and_cache(db, monkeypatch):
    monkeypatch.setattr(hardcover, "HISTORY_PAGE_SIZE", 2)
    await db.upsert_member(Member(name="Marc", color="#aa0000", hardcover_token="first-token"))
    await db.upsert_member(Member(name="Partner", color="#00aa00", hardcover_token="second-token"))
    await db.save_result("hardcover", ProviderResult(member="Marc", snapshot={
        "currently_reading": [{"title": "Current Book"}], "recent_finishes": []}))
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append((request.headers["authorization"], body))
        token = request.headers["authorization"]
        if "me {" in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 42 if token.endswith("first-token") else 43}]}})
        if "DiscoverReadBooks" in body["query"]:
            assert body["variables"]["user"] == (42 if token.endswith("first-token") else 43)
            rows = [
                {"book": {"id": 1, "title": "Old Read", "cached_similar_book_ids": [10, 11, 3]}},
                {"book": {"id": 2, "title": "Another Read", "cached_similar_book_ids": [11, 12]}},
                {"book": {"id": 3, "title": "Older Read", "cached_similar_book_ids": [11, 13]}},
            ] if token.endswith("first-token") else []
            offset = body["variables"]["offset"]
            return httpx.Response(200, json={"data": {"user_books": rows[offset:offset + 2]}})
        if "DiscoverSimilarBooks" in body["query"]:
            assert body["variables"]["ids"] == [11, 10, 12, 13]
            return httpx.Response(200, json={"data": {"books": [
                {"id": 10, "title": "Old Read", "description": "", "image": None},
                {"id": 11, "title": "Shared Favorite", "description": "A story",
                 "image": {"url": "https://images.example.test/book.jpg"}},
                {"id": 12, "title": "Current Book", "description": "", "image": None},
                {"id": 13, "title": "New Book", "description": "", "image": None},
            ]}})
        raise AssertionError(body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover.recommendations(client, settings(), db, "Marc", "book")
        count = len(calls)
        again = await discover.recommendations(client, settings(), db, "Marc", "book")
        partner = await discover.recommendations(client, settings(), db, "Partner", "book")
        movies = await discover.recommendations(client, settings(), db, "Marc", "movie")
    assert [r.title for r in result] == ["Shared Favorite", "New Book"]
    assert result == again and len(calls) == count + 2
    assert result[0].source_api == "hardcover" and result[0].seed_title == "Old Read"
    assert result[0].poster_url == "https://images.example.test/book.jpg"
    assert partner == movies == []
    assert [body["variables"]["offset"] for _, body in calls if "DiscoverReadBooks" in body["query"]
            and body["variables"]["user"] == 42] == [0, 2]


async def test_hardcover_discovery_failure_keeps_other_sources(db, caplog):
    await seed_db(db)
    marc = next(m for m in await db.get_members() if m.name == "Marc")
    await db.upsert_member(Member(id=marc.id, name="Marc", color="#aa0000", hardcover_token="private-token"))

    def handler(request):
        if request.url.host == "api.hardcover.app":
            return httpx.Response(200, json={"errors": [{"message": "private-token"}]})
        return make_handler([])(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover.recommendations(client, settings(tastedive_api_key="tdkey"), db, "Marc")
    assert result and all(r.source_api == "tastedive" for r in result)
    assert "Hardcover discovery failed" in caplog.text and "private-token" not in caplog.text


async def test_hardcover_cache_removed_when_member_changes_token_or_is_deleted(db):
    member = await db.upsert_member(Member(name="Reader", hardcover_token="first"))
    key = f"hardcover-discover:{member.id}:test"
    await db.cache_set(key, [{"read_titles": ["Private"]}])
    await db.upsert_member(Member(id=member.id, name=member.name, hardcover_token="second"))
    assert await db.cache_get(key, timedelta(days=1)) is None
    await db.cache_set(key, [{"read_titles": ["Private"]}])
    await db.delete_member(member.id)
    assert await db.cache_get(key, timedelta(days=1)) is None


async def test_recommendations_interleave_media(db, monkeypatch):
    await seed_db(db)
    marc = next(m for m in await db.get_members() if m.name == "Marc")
    await db.upsert_member(Member(id=marc.id, name="Marc", color=marc.color, hardcover_token="token"))

    async def books(client, token):
        return [{"read_titles": ["Old Book"], "items": [
            {"title": "Book One", "medium": "book", "seed_title": "Old Book"},
            {"title": "Book Two", "medium": "book", "seed_title": "Old Book"}]}]

    monkeypatch.setattr(hardcover, "discover_books", books)
    async with httpx.AsyncClient(transport=httpx.MockTransport(make_handler([]))) as client:
        result = await discover.recommendations(client, settings(tmdb_api_key="tmkey"), db, "Marc")
    assert [r.medium for r in result[:2]] == ["book", "show"]


@pytest.mark.parametrize(("item_id", "kind", "path", "response"), [
    ('["tmdb:550",null,null]', "movie", "/3/movie/550", {"poster_path": "/fight.jpg"}),
    ('["tt12345",1,2]', "series", "/3/find/tt12345", {"tv_results": [{"poster_path": "/show.jpg"}]}),
    ('["other",null,null]', "movie", "/3/search/movie", {"results": [{"poster_path": "/other.jpg"}]}),
])
async def test_watch_poster_uses_identifiers_or_title(item_id, kind, path, response):
    def handler(request):
        assert request.url.path == path
        if "/search/" in path:
            assert request.url.params["query"] == "A Title"
        if "/find/" in path:
            assert request.url.params["external_source"] == "imdb_id"
        return httpx.Response(200, json=response)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover.watch_poster(client, "secret", {
            "id": item_id, "content_type": kind, "title": "A Title"})
    assert result and result[0]["url"].startswith("https://image.tmdb.org/t/p/w500/")


async def test_watch_poster_missing_and_unsafe_paths():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json={"results": [{"poster_path": "//evil.test/x.jpg"}]}))) as client:
        assert await discover.watch_poster(client, "secret", {
            "id": "other", "content_type": "movie", "title": "Title"}) == []
        assert await discover.watch_poster(client, "secret", {
            "id": "other", "content_type": "unknown", "title": "Title"}) == []


async def test_watch_poster_endpoint_cache_and_scope(db, caplog):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from app.main import api_watch_poster

    item = {"id": '["tmdb:550",null,null]', "title": "Fight Club", "content_type": "movie",
            "season": None, "episode": None}
    await db.save_result("nuvio", ProviderResult(member="Marc", snapshot={"history": [item]}))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"poster_path": "/fight.jpg"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            service=SimpleNamespace(settings=settings(tmdb_api_key="secret")), db=db, client=client)))
        first = await api_watch_poster(request, "Marc", item["id"])
        second = await api_watch_poster(request, "Marc", item["id"])
        assert first.headers["location"] == second.headers["location"] == "https://image.tmdb.org/t/p/w500/fight.jpg"
        assert len(calls) == 1
        with pytest.raises(HTTPException) as exc:
            await api_watch_poster(request, "Other", item["id"])
        assert exc.value.status_code == 404
        request.app.state.service.settings = settings()
        with pytest.raises(HTTPException) as exc:
            await api_watch_poster(request, "Marc", item["id"])
        assert exc.value.status_code == 404
    assert "secret" not in caplog.text


async def test_watch_poster_failure_is_logged_and_not_cached(db, caplog):
    from types import SimpleNamespace

    from fastapi import HTTPException
    from app.main import api_watch_poster

    item = {"id": '["tmdb:550",null,null]', "title": "Fight Club", "content_type": "movie"}
    await db.save_result("nuvio", ProviderResult(member="Marc", snapshot={"history": [item]}))
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"poster_path": "/ok.jpg"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
            service=SimpleNamespace(settings=settings(tmdb_api_key="secret")), db=db, client=client)))
        with pytest.raises(HTTPException) as exc:
            await api_watch_poster(request, "Marc", item["id"])
        assert exc.value.status_code == 502
        assert (await api_watch_poster(request, "Marc", item["id"])).status_code == 307
    assert len(calls) == 2 and "TMDB poster lookup failed" in caplog.text and "secret" not in caplog.text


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


def test_dashboard_and_api_with_hardcover_only(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "hardcover.sqlite3"))
    monkeypatch.setenv("HARDCOVER_TOKEN", "token")
    monkeypatch.delenv("TASTEDIVE_API_KEY", raising=False)
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    get_settings.cache_clear()

    async def books(client, token):
        return [{"read_titles": ["Older Book"], "items": [
            {"title": "New Book", "medium": "book", "seed_title": "Older Book"}]}]

    async def no_poll(client, members):
        return [], []

    monkeypatch.setattr(hardcover, "discover_books", books)
    monkeypatch.setattr(hardcover, "fetch_members", no_poll)
    with TestClient(app) as client:
        page = client.get("/").text
        assert '<section id="discover" >' in page
        for kind, title in (("book", "Books"), ("show", "TV"), ("movie", "Movies")):
            assert f'id="discover-{kind}-grid"' in page
            assert f'Scroll {title} recommendations right' in page
        result = client.get("/api/discover?medium=book").json()
        assert [(item["title"], item["source_api"]) for item in result] == [("New Book", "hardcover")]
    get_settings.cache_clear()


def test_watched_poster_markup_and_no_key_fallback(tmp_path, monkeypatch):
    import asyncio
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app
    from app.providers import nuvio

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "watch.sqlite3"))
    monkeypatch.setenv("NUVIO_EMAIL", "reader@example.test")
    monkeypatch.setenv("NUVIO_PASSWORD", "password")
    monkeypatch.setenv("NUVIO_API_KEY", "public")
    monkeypatch.setenv("TMDB_API_KEY", "key")
    get_settings.cache_clear()

    async def no_poll(client, settings, db, members):
        return [], []

    monkeypatch.setattr(nuvio, "fetch_members", no_poll)
    with TestClient(app) as client:
        item = {"id": '["tmdb:550",null,null]', "title": "Fight Club", "content_type": "movie",
                "season": None, "episode": None}
        asyncio.run(app.state.db.save_result("nuvio", ProviderResult(member="Household", snapshot={
            "history": [item], "progress": []})))
        page = client.get("/").text
        assert 'class="cover watch-cover"' in page
        assert '/api/watch-poster?member=Household&amp;item_id=' in page
        assert "Fight Club" in page
        app.state.service.settings = settings(tmdb_api_key="")
        assert 'class="cover watch-cover"' not in client.get("/").text
    get_settings.cache_clear()
