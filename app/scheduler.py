import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import Settings
from app.db import Database
from app.models import Member, ProviderResult
from app.notifier import send_digest
from app.providers import hardcover, komga, nuvio, steam

logger = logging.getLogger(__name__)


class Service:
    def __init__(self, settings: Settings, db: Database, client: httpx.AsyncClient,
                 members: list[Member] | None = None):
        self.settings, self.db, self.client = settings, db, client
        self.members: list[Member] = list(members or [])
        self.lock = asyncio.Lock()
        self.update_status()

    def update_status(self) -> None:
        settings, members = self.settings, self.members
        komga_keys = bool(settings.komga_api_key.get_secret_value()) or any(m.komga_api_key for m in members)
        self.status = {name: {"enabled": enabled, "error": None} for name, enabled in (
            ("hardcover", any(m.hardcover_token for m in members)),
            ("komga", bool(settings.komga_url) and komga_keys),
            ("nuvio", settings.nuvio_enabled and any(m.nuvio_profile_id is not None for m in members)),
            ("steam", bool(settings.steam_api_key.get_secret_value()) and any(m.steam_id for m in members)),
        )}

    async def reload_members(self) -> None:
        self.members = await self.db.get_members()
        self.update_status()

    async def _sync(self, name: str, job: Callable[[], Awaitable[tuple[list[ProviderResult], list[str]]]]) -> None:
        if not self.status[name]["enabled"]:
            return
        try:
            results, failed = await job()
            for result in results:
                await self.db.save_result(name, result)
            self.status[name]["error"] = f"Sync failed for {', '.join(failed)}; see server logs." if failed else None
        except Exception:
            # A provider outage must not prevent the remaining providers from syncing.
            logger.exception("Failed to poll %s", name)
            self.status[name]["error"] = "Sync failed; see server logs."

    async def poll(self) -> None:
        async with self.lock:
            settings, members = self.settings, self.members
            await self._sync("hardcover", lambda: hardcover.fetch_members(self.client, members, self.db))
            await self._sync("komga", lambda: komga.fetch_all(
                self.client, settings.komga_url, settings.komga_api_key.get_secret_value(), members))
            await self._sync("nuvio", lambda: nuvio.fetch_members(self.client, settings, self.db, members))
            await self._sync("steam", lambda: steam.fetch_members(
                self.client, settings.steam_api_key.get_secret_value(), self.db, members))

    async def digest(self) -> None:
        if not self.settings.ntfy_url:
            logger.warning("Skipping weekly digest: NTFY_URL is not configured")
            return
        try:
            async with self.lock:
                await send_digest(self.client, self.settings, await self.db.digest())
        except Exception:
            logger.exception("Weekly notification failed")

    def scheduler(self) -> AsyncIOScheduler:
        timezone = ZoneInfo(self.settings.tz)
        scheduler = AsyncIOScheduler(timezone=timezone)
        scheduler.add_job(self.poll, "interval", minutes=15, next_run_time=datetime.now(UTC),
                          id="poll", max_instances=1, coalesce=True)
        self.reschedule_digest(scheduler)
        return scheduler

    def reschedule_digest(self, scheduler: AsyncIOScheduler) -> None:
        if scheduler.get_job("digest"):
            scheduler.remove_job("digest")
        if self.settings.digest_enabled != "1":
            return
        hour, minute = (int(part) for part in self.settings.digest_time.split(":"))
        trigger = CronTrigger(day_of_week=self.settings.digest_day, hour=hour, minute=minute,
                              timezone=ZoneInfo(self.settings.tz))
        scheduler.add_job(self.digest, trigger, id="digest", max_instances=1, coalesce=True,
                          misfire_grace_time=3600)
