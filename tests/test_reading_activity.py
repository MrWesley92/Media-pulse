import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import Database
from app.models import Member, ProviderResult, WeeklyEvent
from app.notifier import format_digest
from app.providers import hardcover, komga
from app.scheduler import Service


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "reading.sqlite3"))
    await database.initialize()
    return database


async def test_hardcover_progress_baseline_changes_and_finishing(db):
    pages = {"A": 10, "B": 30}
    finished = False

    def handler(request):
        body = json.loads(request.content)
        if "MediaPulse" not in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 1}]}})
        name = request.headers["authorization"].split()[-1]
        row = {"id": 7, "book": {"title": "Book", "pages": 100, "contributions": []},
               "user_book_reads": [{"id": 3, "progress_pages": pages[name],
                                     "finished_at": datetime.now(UTC).isoformat() if finished else None}]}
        return httpx.Response(200, json={"data": {
            "current": [] if finished else [row], "finished": [row] if finished else []}})

    members = [Member(name="A", color="#aa0000", hardcover_token="A"),
               Member(name="B", color="#00bb00", hardcover_token="B")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for member in members:
            baseline = await hardcover.fetch(client, member.hardcover_token, member, db)
            assert not baseline.events
            await db.save_result("hardcover", baseline)

        pages["A"] = 25
        updated = await hardcover.fetch(client, "A", members[0], db)
        assert [(event.member, event.detail) for event in updated.events] == [
            ("A", "15 pages read (page 25)")]
        await db.save_result("hardcover", updated)
        unchanged = await hardcover.fetch(client, "A", members[0], db)
        assert unchanged.events == []
        assert (await hardcover.fetch(client, "B", members[1], db)).events == []

        pages["A"] = 100
        finished = True
        result = await hardcover.fetch(client, "A", members[0], db)
        assert {event.kind for event in result.events} == {"finished", "reading_progress"}
        assert next(e.detail for e in result.events if e.kind == "reading_progress") == "75 pages read (page 100)"
        await db.save_result("hardcover", result)

    digest = await db.digest()
    assert sum(e.kind == "reading_progress" for e in digest.events) == 2
    assert "### Reading progress" in format_digest(digest)


async def test_scheduled_poll_persists_hardcover_progress(db):
    pages = 10
    member = await db.upsert_member(Member(name="Reader", hardcover_token="token"))

    def handler(request):
        body = json.loads(request.content)
        if "MediaPulse" not in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 1}]}})
        return httpx.Response(200, json={"data": {"current": [{
            "id": 1, "book": {"title": "Novel", "contributions": []},
            "user_book_reads": [{"progress_pages": pages}]}], "finished": []}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = Service(Settings(_env_file=None), db, client, [member])
        await service.poll()
        pages = 20
        await service.poll()
        await service.poll()

    events = (await db.digest()).events
    assert [(e.member, e.kind, e.detail) for e in events] == [
        ("Reader", "reading_progress", "10 pages read (page 20)")]


async def test_komga_completed_history_pagination_and_dedup(db):
    now = datetime.now(UTC).replace(microsecond=0)
    calls = []

    def row(id, timestamp, completed=True):
        return {"id": id, "name": f"Chapter {id}", "seriesTitle": "Manga",
                "readProgress": {"completed": completed, "readDate": timestamp.isoformat()}}

    def handler(request):
        calls.append((request.headers["x-api-key"], request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/books"):
            assert request.url.params["read_status"] == "READ"
            assert request.url.params["sort"] == "readProgress.readDate,desc"
            page = int(request.url.params["page"])
            rows = ([row("1", now - timedelta(hours=1)), row("2", now - timedelta(days=1))]
                    if page == 0 else [row("old", now - timedelta(days=8))])
            return httpx.Response(200, json={"content": rows, "last": page == 1})
        return httpx.Response(200, json={"content": [], "last": True})

    member = Member(name="Marc", color="#123456", komga_api_key="personal")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        for _ in range(2):
            results, failed = await komga.fetch_all(client, "https://komga.test", "", [member])
            assert not failed
            assert len(results[0].events) == 2
            await db.save_result("komga", results[0])

    events = (await db.digest()).events
    assert len(events) == 2
    assert all(e.member == "Marc" and e.kind == "chapter_read" and "Manga" in e.detail for e in events)
    assert sum(path.endswith("/books") and params["page"] == "1" for _, path, params in calls) == 2
    digest_text = format_digest(await db.digest())
    assert "### Chapters read" in digest_text and "Chapter 1" in digest_text


async def test_komga_same_key_does_not_duplicate_shared_activity():
    now = datetime.now(UTC) - timedelta(minutes=1)

    def handler(request):
        rows = ([{"id": "1", "name": "Chapter", "seriesTitle": "Series",
                  "readProgress": {"completed": True, "readDate": now.isoformat()}}]
                if request.url.path.endswith("/books") else [])
        return httpx.Response(200, json={"content": rows, "last": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, failed = await komga.fetch_all(client, "https://komga.test", "key",
                                                [Member(name="Marc", komga_api_key="key")])
    assert not failed
    assert not results[0].events
    assert [event.member for event in results[1].events] == ["Marc"]


def test_reading_events_appear_in_member_filterable_feed(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "dashboard.sqlite3"))
    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as client:
        now = datetime.now(UTC) - timedelta(minutes=1)
        client.portal.call(app.state.db.save_result, "hardcover", ProviderResult(
            member="Household", events=[WeeklyEvent(
                key="pages", provider="hardcover", kind="reading_progress", timestamp=now,
                title="A book", detail="15 pages read (page 25)", member="Household")]))
        client.portal.call(app.state.db.save_result, "komga", ProviderResult(
            member="Household", events=[WeeklyEvent(
                key="chapter", provider="komga", kind="chapter_read", timestamp=now,
                title="Chapter 1", detail="Chapter read - Manga", member="Household")]))
        html = client.get("/").text
        assert 'data-member="Household" data-kind="reading_progress"' in html
        assert 'data-member="Household" data-kind="chapter_read"' in html
        assert "15 pages read (page 25)" in html
        assert "Chapter read - Manga" in html
    get_settings.cache_clear()
