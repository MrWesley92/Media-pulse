import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite

from app.models import (SHARED_COLOR, SHARED_MEMBER, Digest, Member, ProviderResult, WeeklyEvent,
                        normalize_title)


class MemberConflict(ValueError):
    """A member name or Nuvio profile is already in use."""


async def _columns(db: aiosqlite.Connection, table: str) -> set[str]:
    async with db.execute(f"PRAGMA table_info({table})") as rows:
        return {row[1] async for row in rows}


def _member(row) -> Member:
    return Member(id=row[0], name=row[1], color=row[2], hardcover_token=row[3] or None,
                  nuvio_profile_id=row[4] or None, komga_api_key=row[5] or None, steam_id=row[6] or None)


MEMBER_COLUMNS = "id, name, color, hardcover_token, nuvio_profile_id, komga_api_key, steam_id"


class Database:
    def __init__(self, path: str):
        self.path = path

    async def initialize(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS cursors (
                    name TEXT PRIMARY KEY, value INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS service_settings (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS members (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    color TEXT NOT NULL,
                    hardcover_token TEXT,
                    nuvio_profile_id TEXT,
                    komga_api_key TEXT,
                    steam_id TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS members_nuvio_profile
                    ON members(nuvio_profile_id) WHERE nuvio_profile_id IS NOT NULL;
            """)
            if "steam_id" not in await _columns(db, "members"):
                await db.execute("ALTER TABLE members ADD COLUMN steam_id TEXT")
            snapshot_columns = await _columns(db, "snapshots")
            if snapshot_columns and "member" not in snapshot_columns:
                # Snapshots are only a cache; the next poll rebuilds them per member.
                await db.execute("DROP TABLE snapshots")
            if (event_columns := await _columns(db, "weekly_events")) and "member" not in event_columns:
                # Legacy activity belonged to the single user; shared Komga additions stay shared.
                await db.executescript("""
                    BEGIN;
                    DROP INDEX IF EXISTS events_timestamp;
                    ALTER TABLE weekly_events RENAME TO weekly_events_legacy;
                    CREATE TABLE weekly_events (
                        key TEXT NOT NULL, member TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL,
                        kind TEXT NOT NULL, timestamp TEXT NOT NULL, title TEXT NOT NULL,
                        detail TEXT NOT NULL, PRIMARY KEY (key, member)
                    );
                    INSERT INTO weekly_events (key, member, provider, kind, timestamp, title, detail)
                        SELECT key, CASE WHEN provider = 'komga' THEN '' ELSE 'Household' END,
                               provider, kind, timestamp, title, detail FROM weekly_events_legacy;
                    DROP TABLE weekly_events_legacy;
                    COMMIT;
                """)
            await db.executescript("""
                CREATE TABLE IF NOT EXISTS snapshots (
                    provider TEXT NOT NULL, member TEXT NOT NULL DEFAULT '',
                    data TEXT NOT NULL, updated_at TEXT NOT NULL,
                    PRIMARY KEY (provider, member)
                );
                CREATE TABLE IF NOT EXISTS weekly_events (
                    key TEXT NOT NULL, member TEXT NOT NULL DEFAULT '', provider TEXT NOT NULL,
                    kind TEXT NOT NULL, timestamp TEXT NOT NULL, title TEXT NOT NULL,
                    detail TEXT NOT NULL, PRIMARY KEY (key, member)
                );
                CREATE INDEX IF NOT EXISTS events_timestamp ON weekly_events(timestamp);
                CREATE TABLE IF NOT EXISTS discovery_cache (
                    key TEXT PRIMARY KEY, data TEXT NOT NULL, fetched_at TEXT NOT NULL
                );
            """)
            await db.commit()

    async def cache_get(self, key: str, max_age: timedelta) -> list | None:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT data, fetched_at FROM discovery_cache WHERE key = ?", (key,)) as rows:
                row = await rows.fetchone()
        if row and datetime.now(UTC) - datetime.fromisoformat(row[1]) < max_age:
            return json.loads(row[0])
        return None

    async def cache_set(self, key: str, data: list) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "INSERT INTO discovery_cache VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET data=excluded.data, fetched_at=excluded.fetched_at",
                (key, json.dumps(data), datetime.now(UTC).isoformat()))
            await db.commit()

    async def known_titles(self) -> dict[str, set[str]]:
        """Normalized titles already read, being read, or watched, keyed by member.

        The empty-string key holds the shared Komga library, which applies to everyone.
        """
        known: dict[str, set[str]] = {}
        for provider, rows in (await self.snapshots()).items():
            for member, row in rows.items():
                data, titles = row["data"], known.setdefault(member, set())
                if provider == "hardcover":
                    items = data.get("currently_reading", []) + data.get("recent_finishes", [])
                    titles.update(normalize_title(i["title"]) for i in items)
                elif provider == "komga":
                    groups = list(data.get("new_by_series", {}).items()) + [
                        (i.get("series"), [i]) for i in data.get("on_deck", [])]
                    titles.update(normalize_title(name) for name, _ in groups if name)
                elif provider == "nuvio":
                    items = data.get("history", []) + data.get("progress", [])
                    titles.update(normalize_title(i["title"]) for i in items)
        return known

    async def service_settings(self) -> dict[str, str]:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT name, value FROM service_settings") as rows:
                return {name: value async for name, value in rows}

    async def save_service_settings(self, values: dict[str, str], clear_snapshots: set[str]) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.executemany(
                "INSERT INTO service_settings VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                values.items(),
            )
            for provider in clear_snapshots:
                await db.execute("DELETE FROM snapshots WHERE provider = ?", (provider,))
            await db.commit()

    async def cursor(self, name: str) -> int | None:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT value FROM cursors WHERE name = ?", (name,)) as rows:
                row = await rows.fetchone()
        return row[0] if row else None

    async def snapshot(self, provider: str, member: str) -> dict | None:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT data, updated_at FROM snapshots WHERE provider = ? AND member = ?",
                                  (provider, member)) as rows:
                row = await rows.fetchone()
        return {"data": json.loads(row[0]), "updated_at": row[1]} if row else None

    async def snapshots(self) -> dict[str, dict[str, dict]]:
        """Return cached snapshots as ``{provider: {member: {"data", "updated_at"}}}``."""
        result: dict[str, dict[str, dict]] = {}
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT provider, member, data, updated_at FROM snapshots") as rows:
                async for provider, member, data, updated in rows:
                    result.setdefault(provider, {})[member] = {"data": json.loads(data), "updated_at": updated}
        return result

    async def save_result(self, provider: str, result: ProviderResult) -> None:
        now = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "INSERT INTO snapshots (provider, member, data, updated_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(provider, member) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at",
                (provider, result.member, json.dumps(result.snapshot), now),
            )
            for event in result.events:
                await db.execute(
                    "INSERT INTO weekly_events (key, member, provider, kind, timestamp, title, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(key, member) DO UPDATE SET detail=excluded.detail",
                    (event.key, event.member or result.member, event.provider, event.kind,
                     event.timestamp.astimezone(UTC).isoformat(), event.title, event.detail),
                )
            for name, value in result.cursors.items():
                await db.execute(
                    "INSERT INTO cursors VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                    (name, value),
                )
            await db.commit()

    async def digest(self, end: datetime | None = None) -> Digest:
        end = (end or datetime.now(UTC)).astimezone(UTC)
        start = end - timedelta(days=7)
        async with aiosqlite.connect(self.path) as db:
            async with db.execute("SELECT name, color FROM members ORDER BY id") as rows:
                members = [(name, color) async for name, color in rows]
            async with db.execute(
                "SELECT key, member, provider, kind, timestamp, title, detail FROM weekly_events "
                "WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp DESC, key",
                (start.isoformat(), end.isoformat()),
            ) as rows:
                records = [r async for r in rows]
        colors = dict(members)
        events = [WeeklyEvent(key=r[0], member=r[1] or SHARED_MEMBER,
                              member_color=colors.get(r[1] or SHARED_MEMBER, SHARED_COLOR),
                              provider=r[2], kind=r[3], timestamp=r[4], title=r[5], detail=r[6])
                  for r in records]
        return Digest(start=start, end=end, events=events, members=[name for name, _ in members])

    async def get_members(self) -> list[Member]:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(f"SELECT {MEMBER_COLUMNS} FROM members ORDER BY id") as rows:
                return [_member(row) async for row in rows]

    async def get_member(self, member_id: int) -> Member | None:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(f"SELECT {MEMBER_COLUMNS} FROM members WHERE id = ?", (member_id,)) as rows:
                row = await rows.fetchone()
        return _member(row) if row else None

    async def upsert_member(self, member: Member) -> Member:
        """Create a member, or update the one with ``member.id``.

        Secrets left as ``None`` keep their stored value; ``""`` clears them. Changing a
        linked service discards that member's cached snapshot so stale data is not shown.
        """
        name = member.name.strip()
        profile = member.nuvio_profile_id or None
        steam = member.steam_id or None
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            existing = None
            if member.id is not None:
                async with db.execute(f"SELECT {MEMBER_COLUMNS} FROM members WHERE id = ?", (member.id,)) as rows:
                    row = await rows.fetchone()
                if row is None:
                    raise LookupError("Member not found")
                existing = _member(row)
            async with db.execute("SELECT 1 FROM members WHERE name = ? AND id IS NOT ?", (name, member.id)) as rows:
                if await rows.fetchone():
                    raise MemberConflict("A member with that name already exists.")
            if profile is not None:
                async with db.execute("SELECT 1 FROM members WHERE nuvio_profile_id = ? AND id IS NOT ?",
                                      (profile, member.id)) as rows:
                    if await rows.fetchone():
                        raise MemberConflict("That Nuvio profile is already linked to another member.")

            def resolve(new: str | None, old: str | None) -> str | None:
                return old if new is None else (new or None)

            hardcover = resolve(member.hardcover_token, existing.hardcover_token if existing else None)
            komga = resolve(member.komga_api_key, existing.komga_api_key if existing else None)
            if existing is None:
                cursor = await db.execute(
                    "INSERT INTO members (name, color, hardcover_token, nuvio_profile_id, komga_api_key, steam_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)", (name, member.color, hardcover, profile, komga, steam))
                member_id = cursor.lastrowid
            else:
                member_id = existing.id
                await db.execute(
                    "UPDATE members SET name=?, color=?, hardcover_token=?, nuvio_profile_id=?, komga_api_key=?, "
                    "steam_id=? WHERE id=?", (name, member.color, hardcover, profile, komga, steam, member_id))
                if existing.name != name:
                    await db.execute("UPDATE snapshots SET member=? WHERE member=?", (name, existing.name))
                    await db.execute("UPDATE weekly_events SET member=? WHERE member=?", (name, existing.name))
                for provider, changed in (("hardcover", hardcover != existing.hardcover_token),
                                          ("nuvio", profile != existing.nuvio_profile_id),
                                          ("komga", komga != existing.komga_api_key),
                                          ("steam", steam != existing.steam_id)):
                    if changed:
                        await db.execute("DELETE FROM snapshots WHERE provider = ? AND member = ?", (provider, name))
                        if provider == "hardcover":
                            await db.execute("DELETE FROM discovery_cache WHERE key LIKE ?",
                                             (f"hardcover-discover:{member_id}:%",))
            await db.commit()
        return Member(id=member_id, name=name, color=member.color, hardcover_token=hardcover,
                      nuvio_profile_id=profile, komga_api_key=komga, steam_id=steam)

    async def delete_member(self, member_id: int) -> bool:
        """Delete a member together with their cached snapshots, activity and sync cursors."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(f"SELECT {MEMBER_COLUMNS} FROM members WHERE id = ?", (member_id,)) as rows:
                row = await rows.fetchone()
            if row is None:
                return False
            member = _member(row)
            await db.execute("DELETE FROM members WHERE id = ?", (member_id,))
            await db.execute("DELETE FROM snapshots WHERE member = ?", (member.name,))
            await db.execute("DELETE FROM weekly_events WHERE member = ?", (member.name,))
            await db.execute("DELETE FROM discovery_cache WHERE key LIKE ?", (f"hardcover-discover:{member_id}:%",))
            if member.nuvio_profile_id:
                await db.executemany("DELETE FROM cursors WHERE name = ?",
                                     [(f"nuvio_history_{member.nuvio_profile_id}",),
                                      (f"nuvio_progress_{member.nuvio_profile_id}",)])
            await db.commit()
        return True

    async def seed_members(self, default: Member) -> bool:
        """Insert ``default`` when no members exist yet. Returns whether it was inserted."""
        async with aiosqlite.connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute("SELECT COUNT(*) FROM members") as rows:
                if (await rows.fetchone())[0]:
                    return False
            await db.execute(
                "INSERT INTO members (name, color, hardcover_token, nuvio_profile_id, komga_api_key) "
                "VALUES (?, ?, ?, ?, ?)",
                (default.name, default.color, default.hardcover_token or None,
                 default.nuvio_profile_id or None, default.komga_api_key or None))
            await db.commit()
        return True
