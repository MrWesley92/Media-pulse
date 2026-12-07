import json
import logging
import re
from datetime import timedelta
from hashlib import sha256

import httpx

from app.config import Settings
from app.db import Database
from app.models import Recommendation, WeeklyEvent, normalize_title
from app.providers import hardcover

logger = logging.getLogger(__name__)

TASTEDIVE_URL = "https://tastedive.com/api/similar"
TMDB_URL = "https://api.themoviedb.org/3"
POSTER_BASE = "https://image.tmdb.org/t/p/w500"
CACHE_TTL = timedelta(hours=24)
MEDIA = ("book", "movie", "show")
LIMIT = 15
MAX_SEEDS = 3
EPISODE_RE = re.compile(r"^S\d+E\d+$", re.IGNORECASE)


def seed_medium(event: WeeklyEvent) -> str | None:
    if event.kind == "finished":
        return "book"
    if event.kind == "watched":
        show = EPISODE_RE.match(event.detail) or event.detail.lower() in ("series", "show", "tv")
        return "show" if show else "movie"
    return None


def pick_seeds(events: list[WeeklyEvent], member: str | None, limit: int = MAX_SEEDS) -> list[tuple[WeeklyEvent, str]]:
    """The most recent distinct completed items, optionally scoped to one member."""
    seen: set[tuple[str, str]] = set()
    seeds = []
    for event in sorted(events, key=lambda e: e.timestamp, reverse=True):
        medium = seed_medium(event)
        key = (event.member, normalize_title(event.title))
        if medium is None or key in seen or (member and event.member != member):
            continue
        seen.add(key)
        seeds.append((event, medium))
        if len(seeds) == limit:
            break
    return seeds


def _pick(row: dict, *names: str) -> str:
    return next((str(row[n]) for n in names if row.get(n)), "")


async def tastedive(client: httpx.AsyncClient, key: str, title: str, medium: str,
                    target: str | None) -> list[dict]:
    params = {"q": f"{medium}:{title}", "info": 1, "limit": LIMIT, "k": key}
    if target:
        params["type"] = target
    response = await client.get(TASTEDIVE_URL, params=params)
    response.raise_for_status()
    results = (response.json().get("similar") or response.json().get("Similar") or {})
    results = results.get("results") or results.get("Results") or []
    items = []
    for row in results:
        kind = _pick(row, "type", "Type").lower()
        name = _pick(row, "name", "Name")
        if kind in MEDIA and name:
            items.append({"title": name, "medium": kind, "description": _pick(row, "wTeaser", "description"),
                          "poster_url": None})
    return items


async def tmdb(client: httpx.AsyncClient, key: str, title: str, medium: str) -> list[dict]:
    path = "movie" if medium == "movie" else "tv"
    search = await client.get(f"{TMDB_URL}/search/{path}", params={"api_key": key, "query": title})
    search.raise_for_status()
    found = search.json().get("results") or []
    if not found:
        return []
    response = await client.get(f"{TMDB_URL}/{path}/{found[0]['id']}/recommendations", params={"api_key": key})
    response.raise_for_status()
    items = []
    for row in (response.json().get("results") or [])[:LIMIT]:
        name = row.get("title") or row.get("name")
        if name:
            poster = row.get("poster_path")
            items.append({"title": name, "medium": medium, "description": row.get("overview") or "",
                          "poster_url": f"{POSTER_BASE}{poster}" if poster else None})
    return items


async def watch_poster(client: httpx.AsyncClient, key: str, item: dict) -> list[dict]:
    content_type = str(item.get("content_type") or "").lower()
    if content_type in ("series", "show", "tv"):
        kind = "tv"
    elif content_type == "movie":
        kind = "movie"
    else:
        return []
    try:
        content_id = json.loads(item["id"])[0]
    except (ValueError, TypeError, IndexError, KeyError):
        content_id = ""
    content_id = str(content_id)
    if re.fullmatch(r"tmdb:\d+", content_id):
        response = await client.get(f"{TMDB_URL}/{kind}/{content_id[5:]}", params={"api_key": key})
        response.raise_for_status()
        found = [response.json()]
    elif re.fullmatch(r"tt\d+", content_id):
        response = await client.get(f"{TMDB_URL}/find/{content_id}",
                                    params={"api_key": key, "external_source": "imdb_id"})
        response.raise_for_status()
        found = response.json().get(f"{kind}_results") or []
    else:
        response = await client.get(f"{TMDB_URL}/search/{kind}",
                                    params={"api_key": key, "query": item["title"]})
        response.raise_for_status()
        found = response.json().get("results") or []
    poster = found[0].get("poster_path") if found else None
    if not isinstance(poster, str) or not re.fullmatch(r"/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)", poster):
        return []
    return [{"url": f"{POSTER_BASE}{poster}"}]


async def cached_lookup(db: Database, key: str, load) -> list[dict]:
    hit = await db.cache_get(key, CACHE_TTL)
    if hit is not None:
        return hit
    items = await load()
    await db.cache_set(key, items)
    return items


async def recommendations(client: httpx.AsyncClient, settings: Settings, db: Database,
                          member: str | None = None, medium: str = "all") -> list[Recommendation]:
    """Recommend from recent viewing and each member's complete Hardcover read history."""
    target = None if medium == "all" else medium
    td_key = settings.tastedive_api_key.get_secret_value()
    tmdb_key = settings.tmdb_api_key.get_secret_value()
    known = await db.known_titles()
    output: list[Recommendation] = []
    if target in (None, "book"):
        for person in await db.get_members():
            if not person.hardcover_token or (member and person.name != member):
                continue
            token = person.hardcover_token
            cache_key = f"hardcover-discover:{person.id}:{sha256(token.encode()).hexdigest()}"
            try:
                data = await cached_lookup(db, cache_key, lambda: hardcover.discover_books(client, token))
            except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
                logger.warning("Hardcover discovery failed for %r (%s)", person.name, type(exc).__name__)
                continue
            history = data[0]
            owned = known.setdefault(person.name, set())
            owned.update(normalize_title(title) for title in history["read_titles"])
            seen = set()
            for item in history["items"]:
                norm = normalize_title(item["title"])
                if norm in owned or norm in known.get("", set()) or norm in seen:
                    continue
                seen.add(norm)
                output.append(Recommendation(member=person.name, member_color=person.color,
                                             source_api="hardcover", **item))
    seeds = pick_seeds((await db.digest()).events, member)
    for event, seed_kind in seeds:
        seed_norm = normalize_title(event.title)
        sources = []
        if td_key:
            sources.append(("tastedive", f"tastedive:{seed_kind}:{target or 'all'}:{seed_norm}",
                            lambda e=event, k=seed_kind: tastedive(client, td_key, e.title, k, target)))
        if tmdb_key and seed_kind != "book" and target in (None, seed_kind):
            sources.append(("tmdb", f"tmdb:{seed_kind}:{seed_norm}",
                            lambda e=event, k=seed_kind: tmdb(client, tmdb_key, e.title, k)))
        owned = known.get(event.member, set()) | known.get("", set())
        seen = {seed_norm}
        for source, cache_key, load in sources:
            try:
                items = await cached_lookup(db, cache_key, load)
            except httpx.HTTPError as exc:
                # Never log the exception text: it contains the request URL and API key.
                status = getattr(getattr(exc, "response", None), "status_code", "")
                logger.warning("%s lookup failed for %r (%s %s)", source, event.title, type(exc).__name__, status)
                continue
            for item in items:
                norm = normalize_title(item["title"])
                if (target and item["medium"] != target) or norm in owned or (norm, item["medium"]) in seen \
                        or norm == seed_norm:
                    continue
                seen.add((norm, item["medium"]))
                output.append(Recommendation(seed_title=event.title, member=event.member,
                                             member_color=event.member_color, source_api=source, **item))
    groups = {kind: [item for item in output if item.medium == kind] for kind in MEDIA}
    return [items[index] for index in range(max((len(items) for items in groups.values()), default=0))
            for items in groups.values() if index < len(items)]
