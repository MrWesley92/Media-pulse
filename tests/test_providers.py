import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.config import Settings
from app.db import Database
from app.models import Member
from app.providers import hardcover, komga, nuvio
from app.scheduler import Service


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.sqlite3"))
    await database.initialize()
    return database


async def test_hardcover_fetch():
    today = datetime.now(UTC).date().isoformat()
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert request.headers["authorization"] == "Bearer token"
        if "me" in body["query"] and "MediaPulse" not in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 42}]}})
        metadata = {"title": "A Book", "pages": 200, "image": {"url": "https://images.example.test/book.jpg"},
                    "contributions": [{"author": {"name": "Author"}}]}
        return httpx.Response(200, json={"data": {
            "current": [{"id": 1, "book": metadata, "user_book_reads": [{"progress": 25, "progress_pages": 50}]}],
            "finished": [{"id": 2, "updated_at": today, "book": metadata,
                          "user_book_reads": [{"id": 9, "finished_at": today}]}],
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await hardcover.fetch(client, "token")
    assert requests[1]["variables"]["user"] == 42
    assert result.snapshot["currently_reading"][0]["progress_pages"] == 50
    assert result.snapshot["currently_reading"][0]["cover_url"] == "https://images.example.test/book.jpg"
    assert "image { url }" in requests[1]["query"]
    assert result.snapshot["recent_finishes"][0]["author"] == "Author"
    assert len(result.events) == 1


async def test_hardcover_graphql_errors():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"errors": [{"message": "bad"}]}))) as client:
        with pytest.raises(ValueError, match="GraphQL"):
            await hardcover.fetch(client, "token")


async def test_komga_pagination_and_grouping():
    now = datetime.now(UTC).isoformat()
    seen = []

    def handler(request):
        assert request.headers["x-api-key"] == "key"
        page = int(request.url.params["page"])
        endpoint = request.url.path.rsplit("/", 1)[-1]
        seen.append((endpoint, page))
        row = {"id": f"{endpoint}{page}", "name": "Issue", "seriesTitle": "Series", "created": now}
        return httpx.Response(200, json={"content": [row], "last": endpoint == "ondeck" or page == 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await komga.fetch(client, "https://komga.test", "key")
    assert ("latest", 1) in seen
    assert len(result.snapshot["new_by_series"]["Series"]) == 2
    assert len(result.snapshot["on_deck"]) == 1
    assert len(result.events) == 2


async def test_nuvio_snapshot_delta_atomic_dedup(db):
    now = int(datetime.now(UTC).timestamp() * 1000)
    calls = []
    phase = 0

    def handler(request):
        nonlocal phase
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        calls.append((path, body))
        if path == "token":
            assert request.headers["apikey"] == "public"
            return httpx.Response(200, json={"access_token": "access"})
        assert request.headers["authorization"] == "Bearer access"
        assert body["p_profile_id"] == 7
        if path.startswith("sync_get_"):
            return httpx.Response(200, json=10)
        if path == "sync_pull_watched_items":
            return httpx.Response(200, json=[{"content_id": "movie", "title": "Movie", "content_type": "movie", "watched_at": now}])
        if path == "sync_pull_watch_progress":
            return httpx.Response(200, json=[{"progress_key": "old", "content_id": "old", "last_watched": now}])
        if path == "sync_pull_watch_history_delta":
            rows = ([{"event_id": 11, "operation": "upsert", "content_id": "movie", "title": "Movie",
                      "content_type": "movie", "watched_at": now}] if body["p_since_event_id"] == 10 else [])
            return httpx.Response(200, json=rows)
        if path == "sync_pull_watch_progress_delta":
            rows = ([{"event_id": 12, "operation": "delete", "progress_key": "old", "content_id": "old"},
                     {"event_id": 11, "operation": "upsert", "progress_key": "new", "content_id": "new", "last_watched": now}]
                    if body["p_since_event_id"] == 10 else [])
            return httpx.Response(200, json=rows)
        raise AssertionError(path)

    settings = Settings(_env_file=None, nuvio_email="user@test", nuvio_password="pass",
                        nuvio_api_key="public", nuvio_profile_id=7)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        first = await nuvio.fetch(client, settings, db)
        assert len(first.events) == 2
        assert [x["id"] for x in first.snapshot["progress"]] == ["new"]
        await db.save_result("nuvio", first)
        again = await nuvio.fetch(client, settings, db)
        await db.save_result("nuvio", again)
    assert len((await db.digest()).events) == 1
    assert set(first.cursors.values()) == {11, 12}
    assert any(path == "sync_pull_watch_history_delta" and body["p_since_event_id"] == 11 for path, body in calls)
    assert any(path == "sync_pull_watch_progress_delta" and body["p_since_event_id"] == 12 for path, body in calls)
    assert sum(path.startswith("sync_get_") for path, _ in calls) == 2


async def test_nuvio_failure_does_not_commit(db):
    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "token":
            return httpx.Response(200, json={"access_token": "access"})
        if path.startswith("sync_get_"):
            return httpx.Response(200, json=2)
        if path == "sync_pull_watched_items" or path == "sync_pull_watch_history_delta":
            return httpx.Response(200, json=[])
        return httpx.Response(500)

    settings = Settings(_env_file=None, nuvio_email="u", nuvio_password="p", nuvio_api_key="k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await nuvio.fetch(client, settings, db)
    assert await db.snapshots() == {}


async def test_nuvio_documented_history_rpc_aliases(db):
    seen = []
    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        seen.append(path)
        if path == "token":
            return httpx.Response(200, json={"access_token": "access"})
        if path in ("sync_get_watch_history_delta_cursor", "sync_pull_watch_history_delta"):
            return httpx.Response(404, json={"code": "PGRST202"})
        if "_delta_cursor" in path:
            return httpx.Response(200, json=0)
        return httpx.Response(200, json=[])

    settings = Settings(_env_file=None, nuvio_email="u", nuvio_password="p", nuvio_api_key="k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await nuvio.fetch(client, settings, db)
    assert "sync_get_watched_items_delta_cursor" in seen
    assert "sync_pull_watched_items_delta" in seen


async def test_nuvio_delta_paginates(db, monkeypatch):
    monkeypatch.setattr(nuvio, "LIMIT", 2)
    calls = []
    now = int(datetime.now(UTC).timestamp() * 1000)
    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        if path == "token":
            return httpx.Response(200, json={"access_token": "access"})
        if "_delta_cursor" in path:
            return httpx.Response(200, json=0)
        if path == "sync_pull_watch_history_delta":
            calls.append(body["p_since_event_id"])
            if body["p_since_event_id"] == 0:
                return httpx.Response(200, json=[
                    {"event_id": i, "operation": "upsert", "content_id": str(i), "watched_at": now}
                    for i in (1, 2)])
            if body["p_since_event_id"] == 2:
                return httpx.Response(200, json=[
                    {"event_id": 3, "operation": "upsert", "content_id": "3", "watched_at": now}])
        return httpx.Response(200, json=[])

    settings = Settings(_env_file=None, nuvio_email="u", nuvio_password="p", nuvio_api_key="k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await nuvio.fetch(client, settings, db)
    assert calls == [0, 2]
    assert len(result.snapshot["history"]) == 3
    assert 3 in result.cursors.values()


async def test_failed_provider_does_not_stop_others(db):
    now = datetime.now(UTC).isoformat()

    def handler(request):
        if request.url.host == "api.hardcover.app":
            return httpx.Response(503)
        return httpx.Response(200, json={"last": True, "content": [
            {"id": "1", "name": "Comic", "seriesTitle": "Series", "created": now}
        ]})

    settings = Settings(_env_file=None, komga_url="https://komga.test", komga_api_key="key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = Service(settings, db, client, [Member(name="Marc", hardcover_token="token")])
        await service.poll()
    assert service.status["hardcover"]["error"]
    assert service.status["komga"]["error"] is None
    assert "komga" in await db.snapshots()
