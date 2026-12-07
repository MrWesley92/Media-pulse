import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import Database, MemberConflict
from app.models import Digest, Member, WeeklyEvent
from app.notifier import format_digest
from app.providers import hardcover, komga, nuvio
from app.scheduler import Service


@pytest.fixture
async def db(tmp_path):
    database = Database(str(tmp_path / "test.sqlite3"))
    await database.initialize()
    return database


async def test_member_crud_and_token_preservation(db):
    created = await db.upsert_member(Member(name="Marc", color="#111111", hardcover_token="abcdefgh12345678",
                                            nuvio_profile_id="1", komga_api_key="komgakey"))
    assert created.id is not None
    edited = await db.upsert_member(Member(id=created.id, name="Marc", color="#222222", nuvio_profile_id="1"))
    assert edited.color == "#222222"
    assert edited.hardcover_token == "abcdefgh12345678"  # None keeps the stored secret
    assert edited.komga_api_key == "komgakey"
    cleared = await db.upsert_member(Member(id=created.id, name="Marc", hardcover_token="", nuvio_profile_id="1"))
    assert cleared.hardcover_token is None and cleared.komga_api_key == "komgakey"
    assert [m.name for m in await db.get_members()] == ["Marc"]
    assert "abcdefgh" not in repr(created)
    assert await db.delete_member(created.id) is True
    assert await db.delete_member(created.id) is False
    assert await db.get_members() == []


async def test_member_conflicts_and_rename(db):
    first = await db.upsert_member(Member(name="A", nuvio_profile_id="1"))
    with pytest.raises(MemberConflict):
        await db.upsert_member(Member(name="a"))
    with pytest.raises(MemberConflict):
        await db.upsert_member(Member(name="B", nuvio_profile_id="1"))
    with pytest.raises(LookupError):
        await db.upsert_member(Member(id=999, name="Z"))
    await db.save_result("hardcover", __import__("app.models", fromlist=["ProviderResult"]).ProviderResult(
        member="A", snapshot={"x": 1},
        events=[WeeklyEvent(key="k", provider="hardcover", kind="finished", title="T", timestamp=datetime.now(UTC))]))
    await db.upsert_member(Member(id=first.id, name="Renamed", nuvio_profile_id="1"))
    assert (await db.snapshot("hardcover", "Renamed")) is not None
    assert [e.member for e in (await db.digest()).events] == ["Renamed"]


async def test_seed_default_member_only_when_empty(db):
    assert await db.seed_members(Member(name="Household", hardcover_token="tok")) is True
    assert await db.seed_members(Member(name="Other")) is False
    members = await db.get_members()
    assert [m.name for m in members] == ["Household"] and members[0].hardcover_token == "tok"


def nuvio_handler(calls):
    now = int(datetime.now(UTC).timestamp() * 1000)

    def handler(request):
        path = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content)
        if path == "token":
            calls.append("token")
            return httpx.Response(200, json={"access_token": "a"})
        profile = body["p_profile_id"]
        if path.startswith("sync_get_"):
            return httpx.Response(200, json=profile * 100)
        if path in ("sync_pull_watched_items", "sync_pull_watch_progress"):
            return httpx.Response(200, json=[])
        if path == "sync_pull_watch_history_delta":
            return httpx.Response(200, json=[{"event_id": profile * 100 + 1, "operation": "upsert",
                                              "content_id": f"c{profile}", "title": f"Show {profile}",
                                              "content_type": "movie", "watched_at": now}])
        return httpx.Response(200, json=[])

    return handler


async def test_nuvio_cursors_independent_per_profile(db):
    calls = []
    await db.upsert_member(Member(name="A", color="#aa0000", nuvio_profile_id="1"))
    await db.upsert_member(Member(name="B", color="#00aa00", nuvio_profile_id="2"))
    settings = Settings(_env_file=None, nuvio_email="u@t", nuvio_password="p", nuvio_api_key="k")
    async with httpx.AsyncClient(transport=httpx.MockTransport(nuvio_handler(calls))) as client:
        results, failed = await nuvio.fetch_members(client, settings, db, await db.get_members())
    assert calls == ["token"] and failed == []  # authenticated once
    for result in results:
        await db.save_result("nuvio", result)
    assert await db.cursor("nuvio_history_1") == 101
    assert await db.cursor("nuvio_history_2") == 201
    assert await db.cursor("nuvio_progress_1") == 100
    events = {e.member: e for e in (await db.digest()).events}
    assert events["A"].member_color == "#aa0000" and events["B"].title == "Show 2"
    assert {r.snapshot["history"][0]["member"] for r in results} == {"A", "B"}
    # Deleting a member drops only their cursors.
    await db.delete_member((await db.get_members())[0].id)
    assert await db.cursor("nuvio_history_1") is None and await db.cursor("nuvio_history_2") == 201


async def test_hardcover_loops_members_and_isolates_failures():
    def handler(request):
        token = request.headers["authorization"]
        body = json.loads(request.content)
        if token.endswith("bad"):
            return httpx.Response(500)
        if "MediaPulse" not in body["query"]:
            return httpx.Response(200, json={"data": {"me": [{"id": 1}]}})
        book = {"title": "Book", "pages": 10, "contributions": []}
        return httpx.Response(200, json={"data": {"current": [{"id": 1, "book": book}], "finished": []}})

    members = [Member(name="A", color="#aa0000", hardcover_token="bad"),
               Member(name="B", color="#00bb00", hardcover_token="good"), Member(name="C")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, failed = await hardcover.fetch_members(client, members)
    assert failed == ["A"] and [r.member for r in results] == ["B"]
    book = results[0].snapshot["currently_reading"][0]
    assert book["member"] == "B" and book["member_color"] == "#00bb00"


async def test_komga_shared_feed_and_member_on_deck():
    now = datetime.now(UTC).isoformat()
    keys = []

    def handler(request):
        key = request.headers["x-api-key"]
        endpoint = request.url.path.rsplit("/", 1)[-1]
        keys.append((key, endpoint))
        return httpx.Response(200, json={"last": True, "content": [
            {"id": f"{key}-{endpoint}", "name": "Issue", "seriesTitle": "S", "created": now}]})

    members = [Member(name="A", color="#aa0000", komga_api_key="mine"), Member(name="B")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results, failed = await komga.fetch_all(client, "https://komga.test", "global", members)
    assert failed == [] and keys.count(("mine", "latest")) == 0
    assert [r.member for r in results] == ["", "A"]
    assert results[1].snapshot["on_deck"][0]["member"] == "A"
    assert "new_by_series" in results[0].snapshot


async def test_service_enablement_follows_members(db):
    settings = Settings(_env_file=None, komga_url="https://k.test")
    async with httpx.AsyncClient() as client:
        service = Service(settings, db, client, [Member(name="A")])
        assert not any(s["enabled"] for s in service.status.values())
        await db.upsert_member(Member(name="B", hardcover_token="t", komga_api_key="k"))
        await service.reload_members()
        assert service.status["hardcover"]["enabled"] and service.status["komga"]["enabled"]
        assert not service.status["nuvio"]["enabled"]


def test_digest_grouped_by_member():
    now = datetime.now(UTC)

    def event(key, member, kind, title):
        return WeeklyEvent(key=key, provider="hardcover", kind=kind, title=title, timestamp=now, member=member)

    digest = Digest(start=now - timedelta(days=7), end=now, members=["Marc", "Partner", "Kids"], events=[
        event("1", "Partner", "finished", "Dune"), event("2", "Marc", "watched", "Alien"),
        event("3", "Marc", "finished", "Emma"), event("4", "Household", "added", "Batman #1")])
    text = format_digest(digest)
    order = [text.index(f"## {n}") for n in ("Marc", "Partner", "Kids", "Household")]
    assert order == sorted(order)
    marc = text[text.index("## Marc"):text.index("## Partner")]
    assert "Emma" in marc and "Alien" in marc and "Dune" not in marc
    assert "### Books finished" in marc and "### Watched" in marc
    assert "No activity this week" in text[text.index("## Kids"):text.index("## Household")]
    assert "Batman #1" in text[text.index("## Household"):]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite3"))
    monkeypatch.setenv("HARDCOVER_TOKEN", "envtoken12345678")
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


def form(client, **fields):
    return {"csrf": client.app.state.csrf, **fields}


def test_startup_seeds_household_from_env(client):
    members = client.portal.call(client.app.state.db.get_members)
    assert [m.name for m in members] == ["Household"]
    assert members[0].hardcover_token == "envtoken12345678"


def test_member_http_flow_masks_and_preserves_secrets(client):
    r = client.post("/settings/members", data=form(client, name="Marc", color="#3b82f6",
                    hardcover_token="Bearer secrettoken9999", nuvio_profile_id="3"), follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/settings").text
    assert "secrettoken9999" not in page and "••••9999" in page
    member = next(m for m in client.portal.call(client.app.state.db.get_members) if m.name == "Marc")
    assert member.hardcover_token == "secrettoken9999"
    client.post("/settings/members", data=form(client, id=str(member.id), name="Marc", color="#ff0000",
                nuvio_profile_id="3"), follow_redirects=False)
    kept = client.portal.call(client.app.state.db.get_member, member.id)
    assert kept.hardcover_token == "secrettoken9999" and kept.color == "#ff0000"
    assert client.get(f"/settings?edit={member.id}").status_code == 200


def test_member_validation_and_csrf(client):
    assert client.post("/settings/members", data={"name": "X", "csrf": "bad"}).status_code == 403
    assert client.post("/settings/members", data=form(client, name="X", color="red")).status_code == 400
    assert client.post("/settings/members", data=form(client, name="X", color="#000000",
                                                      nuvio_profile_id="abc")).status_code == 400
    assert client.post("/settings/members", data=form(client, name="household")).status_code == 400


def test_delete_member_requires_csrf(client):
    member = client.portal.call(client.app.state.db.get_members)[0]
    assert client.delete(f"/settings/members/{member.id}").status_code == 403
    r = client.delete(f"/settings/members/{member.id}", headers={"X-CSRF-Token": client.app.state.csrf})
    assert r.status_code == 204
    assert client.delete(f"/settings/members/{member.id}",
                         headers={"X-CSRF-Token": client.app.state.csrf}).status_code == 404


def test_dashboard_pills_badges_and_escaping(client):
    db = client.app.state.db
    client.post("/settings/members", data=form(client, name="Kid", color="#00ff00"), follow_redirects=False)
    now = datetime.now(UTC)
    from app.models import ProviderResult
    client.portal.call(db.save_result, "hardcover", ProviderResult(member="Kid", snapshot={
        "currently_reading": [{"id": "1", "title": "<b>Tale</b>", "author": "A", "member": "", "member_color": ""}],
        "recent_finishes": []}, events=[WeeklyEvent(key="e", provider="hardcover", kind="finished",
                                                    title="<script>alert(1)</script>", timestamp=now, member="Kid")]))
    page = client.get("/").text
    assert 'data-filter="Kid"' in page and 'data-filter=""' in page
    assert 'data-member="Kid"' in page and "#00ff00" in page
    assert "&lt;script&gt;" in page and "<script>alert(1)</script>" not in page
    assert "&lt;b&gt;Tale" in page
    # Only the connected service (Hardcover, via the env token) is shown.
    assert "Currently reading" in page and "Hardcover:" in page
    for hidden in ("New comics", "Continue watching", "Recently watched", "Komga:", "Nuvio:"):
        assert hidden not in page


def test_dashboard_shows_only_connected_services(client):
    client.post("/settings", data=form(client, komga_url="https://komga.test", komga_api_key="k"),
                follow_redirects=False)
    page = client.get("/").text
    assert "New comics" in page and "On deck" in page and "Komga:" in page
    assert "Nuvio:" not in page and "Recently watched" not in page


def test_global_settings_save_keeps_blank_secrets(client):
    data = form(client, komga_url="https://komga.test", komga_api_key="globalkey", nuvio_email="u@t",
                ntfy_url="https://ntfy.test/t")
    assert client.post("/settings", data=data, follow_redirects=False).status_code == 303
    again = form(client, komga_url="https://komga.test", nuvio_email="u@t", ntfy_url="https://ntfy.test/t")
    client.post("/settings", data=again, follow_redirects=False)
    settings = client.app.state.service.settings
    assert settings.komga_api_key.get_secret_value() == "globalkey"
    page = client.get("/settings").text
    assert "globalkey" not in page and "hardcover_token" in page
    bad = form(client, komga_url="ftp://x")
    assert client.post("/settings", data=bad).status_code == 400


def test_digest_schedule_is_configurable(client):
    sched = client.app.state.scheduler
    assert str(sched.get_job("digest").trigger).startswith("cron[day_of_week='sun'")
    data = form(client, digest_enabled="1", digest_day="fri", digest_time="08:30")
    assert client.post("/settings", data=data, follow_redirects=False).status_code == 303
    trigger = str(sched.get_job("digest").trigger)
    assert "day_of_week='fri'" in trigger and "hour='8'" in trigger and "minute='30'" in trigger
    off = form(client)
    client.post("/settings", data=off, follow_redirects=False)
    assert sched.get_job("digest") is None
    assert client.post("/settings", data=form(client, digest_enabled="1", digest_time="25:99")).status_code == 400
