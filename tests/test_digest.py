from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db import Database
from app.models import ActivityEvent, Digest, ProviderResult
from app.notifier import format_digest, send_digest
from app.scheduler import Service


async def test_weekly_window_and_dedup(tmp_path):
    db = Database(str(tmp_path / "db.sqlite3"))
    await db.initialize()
    end = datetime(2026, 12, 6, 19, tzinfo=UTC)
    def event(key, timestamp):
        return ActivityEvent(key=key, provider="hardcover", kind="finished", title=key, timestamp=timestamp)
    result = ProviderResult(events=[event("old", end - timedelta(days=7, seconds=1)),
                                    event("start", end - timedelta(days=7)),
                                    event("end", end)])
    await db.save_result("hardcover", result)
    await db.save_result("hardcover", result)
    digest = await db.digest(end)
    assert [item.key for item in digest.events] == ["start"]


async def test_ntfy_and_quip():
    now = datetime.now(UTC)
    digest = Digest(start=now - timedelta(days=7), end=now, events=[
        ActivityEvent(key="1", provider="hardcover", kind="finished", title="A book", detail="Author", timestamp=now),
        ActivityEvent(key="2", provider="nuvio", kind="watched", title="A film", timestamp=now),
    ])
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200)
    settings = Settings(_env_file=None, ntfy_url="https://ntfy.test/topic", ntfy_token="secret", quip_engine_url="https://quip.test/hook")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await send_digest(client, settings, digest)
    assert "# Media Pulse" in format_digest(digest)
    assert "A book" in requests[0].content.decode()
    assert requests[0].headers["markdown"] == "yes"
    assert requests[0].headers["authorization"] == "Bearer secret"
    assert b'"headline"' in requests[1].content


async def test_notification_failure_is_not_silenced():
    settings = Settings(_env_file=None, ntfy_url="https://ntfy.test/topic")
    now = datetime.now(UTC)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await send_digest(client, settings, Digest(start=now - timedelta(days=7), end=now))


async def test_scheduler_uses_london_sunday(tmp_path):
    db = Database(str(tmp_path / "test.sqlite3"))
    async with httpx.AsyncClient() as client:
        scheduler = Service(Settings(_env_file=None, tz="Europe/London"), db, client).scheduler()
        trigger = scheduler.get_job("digest").trigger
        start = datetime(2026, 6, 1, tzinfo=UTC)
        next_time = trigger.get_next_fire_time(None, start)
        assert next_time.weekday() == 6 and next_time.hour == 19
        assert next_time.tzinfo == ZoneInfo("Europe/London")
        assert next_time.utcoffset() == timedelta(hours=1)


def test_dashboard_startup_and_escaping(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "db.sqlite3"))
    get_settings.cache_clear()
    from app.main import app
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "ok"}
        now = datetime.now(UTC)
        client.portal.call(app.state.db.save_result, "hardcover", ProviderResult(
            snapshot={"currently_reading": [], "recent_finishes": []},
            events=[ActivityEvent(key="x", provider="hardcover", kind="finished",
                                  title="<script>alert(1)</script>", timestamp=now)]))
        response = client.get("/")
        assert response.status_code == 200
        assert "Media Pulse" in response.text
        assert "No services connected yet" in response.text
        assert "&lt;script&gt;" in response.text
        assert "<script>alert(1)</script>" not in response.text
        assert client.get("/api/status").status_code == 200
    get_settings.cache_clear()
