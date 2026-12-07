import hashlib
import hmac
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import SecretStr

from app.config import DIGEST_DAYS, SECRET_FIELDS, SERVICE_FIELDS, Settings, get_settings
from app.db import Database, MemberConflict
from app.models import DEFAULT_COLOR, SHARED_COLOR, SHARED_MEMBER, Member
from app.providers import discover
from app.scheduler import Service

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
PROFILE_RE = re.compile(r"^\d{1,9}$")
STEAM_ID_RE = re.compile(r"^\d{17}$")
MAX_MEMBERS = 20
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_FORM_BYTES = 16 * 1024
MAX_ARTWORK_BYTES = 5 * 1024 * 1024
URL_FIELDS = ("komga_url", "ntfy_url", "quip_engine_url")
GROUPS = {
    "komga": ("komga_url", "komga_api_key"),
    "nuvio": ("nuvio_email", "nuvio_password", "nuvio_api_key"),
    "steam": ("steam_api_key",),
}


def safe_cover_url(value: object) -> str:
    try:
        parsed = urlsplit(str(value or ""))
    except ValueError:
        return ""
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    return str(value)


def safe_color(value: object) -> str:
    return str(value) if COLOR_RE.match(str(value or "")) else SHARED_COLOR


def fmt_date(value: object) -> str:
    try:
        return datetime.fromisoformat(str(value)).strftime("%d %b %H:%M")
    except ValueError:
        return ""


templates.env.filters["safe_cover_url"] = safe_cover_url
templates.env.filters["safe_color"] = safe_color
templates.env.filters["fmt_date"] = fmt_date


def mask(token: str | None) -> str:
    if not token:
        return ""
    return "••••" + (token[-4:] if len(token) >= 12 else "")


def effective_settings(base: Settings, stored: dict[str, str]) -> Settings:
    """Settings saved through the UI override environment values."""
    updates = {}
    for field in SERVICE_FIELDS:
        if field in stored:
            updates[field] = SecretStr(stored[field]) if field in SECRET_FIELDS else stored[field]
    return base.model_copy(update=updates)


@asynccontextmanager
async def lifespan(app: FastAPI):
    base = get_settings()
    db = Database(base.database_path)
    await db.initialize()
    stored = await db.service_settings()
    settings = effective_settings(base, stored)
    token = stored.get("hardcover_token") or base.hardcover_token.get_secret_value()
    profile = str(stored.get("nuvio_profile_id") or base.nuvio_profile_id) if settings.nuvio_email else None
    await db.seed_members(Member(name=SHARED_MEMBER, color=DEFAULT_COLOR, hardcover_token=token or None,
                                 nuvio_profile_id=profile))
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        service = Service(settings, db, client, await db.get_members())
        scheduler = service.scheduler()
        app.state.base_settings, app.state.db, app.state.service = base, db, service
        app.state.scheduler, app.state.client = scheduler, client
        app.state.csrf = secrets.token_urlsafe(32)
        scheduler.start()
        try:
            yield
        finally:
            scheduler.shutdown(wait=False)


app = FastAPI(title="Media Pulse", lifespan=lifespan)


def refresh_poll(request: Request) -> None:
    job = request.app.state.scheduler.get_job("poll")
    if job:
        job.modify(next_run_time=datetime.now(UTC))


async def read_form(request: Request) -> dict[str, str]:
    if not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        raise HTTPException(415, "Unsupported content type")
    body = await request.body()
    if len(body) > MAX_FORM_BYTES:
        raise HTTPException(413, "Form too large")
    parsed = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True)
    if any(len(values) != 1 for values in parsed.values()):
        raise HTTPException(400, "Duplicate form fields")
    form = {key: values[0] for key, values in parsed.items()}
    if not hmac.compare_digest(form.get("csrf", ""), request.app.state.csrf):
        raise HTTPException(403, "Invalid CSRF token")
    return form


async def dashboard_context(request: Request) -> dict:
    db, service = request.app.state.db, request.app.state.service
    members = await db.get_members()
    colors = {m.name: m.color for m in members}
    snapshots = await db.snapshots()
    digest = await db.digest()

    def label(member: str) -> str:
        return member or SHARED_MEMBER

    def tag(item: dict, member: str) -> dict:
        return {**item, "member": label(member), "member_color": colors.get(member, SHARED_COLOR)}

    reading, finished, on_deck, history, progress, games = [], [], [], [], [], []
    series: dict[str, list[dict]] = {}
    synced: dict[str, str] = {}
    shared_present = False
    for provider, rows in snapshots.items():
        for member, row in rows.items():
            data = row["data"]
            synced[provider] = max(synced.get(provider, ""), row["updated_at"])
            if provider == "hardcover":
                reading += [tag(i, member) for i in data.get("currently_reading", [])]
                finished += [tag(i, member) for i in data.get("recent_finishes", [])]
            elif provider == "komga":
                shared_present = shared_present or member == ""
                on_deck += [tag(i, member) for i in data.get("on_deck", [])]
                for name, items in data.get("new_by_series", {}).items():
                    series.setdefault(name, []).extend(tag(i, member) for i in items)
            elif provider == "steam":
                games += [tag(i, member) for i in data.get("games", [])]
            elif provider == "nuvio":
                history += [tag(i, member) for i in data.get("history", [])[:10]]
                progress += [tag(i, member) for i in data.get("progress", [])[:10]]
    games.sort(key=lambda g: g.get("playtime_2weeks", 0), reverse=True)
    history.sort(key=lambda i: i.get("watched_at") or "", reverse=True)
    progress.sort(key=lambda i: i.get("watched_at") or "", reverse=True)
    pills = [{"name": m.name, "color": m.color} for m in members]
    if shared_present and SHARED_MEMBER not in colors:
        pills.append({"name": SHARED_MEMBER, "color": SHARED_COLOR})
    events = [{**e.model_dump(mode="json"), "member": label(e.member)} for e in digest.events]
    return {
        "request": request, "pills": pills, "reading": reading, "finished": finished, "on_deck": on_deck,
        "series": sorted(series.items()), "history": history, "progress": progress, "games": games, "events": events,
        "status": service.status, "synced": synced,
        "watch_posters_enabled": bool(service.settings.tmdb_api_key.get_secret_value()),
        "discover_enabled": bool(any(m.hardcover_token for m in members)
                                 or service.settings.tastedive_api_key.get_secret_value()
                                 or service.settings.tmdb_api_key.get_secret_value()),
    }


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return templates.TemplateResponse(request, "dashboard.html", await dashboard_context(request))


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/status")
async def api_status(request: Request):
    service = request.app.state.service
    return {"providers": service.status, "members": [m.name for m in service.members]}


@app.get("/api/discover")
async def api_discover(request: Request, member: str | None = None, medium: str = "all"):
    if medium not in ("all", *discover.MEDIA):
        raise HTTPException(400, "medium must be one of all, book, movie, show")
    scope = None if member in (None, "", "Everyone") else member
    service = request.app.state.service
    items = await discover.recommendations(request.app.state.client, service.settings, request.app.state.db,
                                           scope, medium)
    return [item.model_dump() for item in items]


@app.get("/api/watch-poster")
async def api_watch_poster(request: Request, member: str, item_id: str):
    service, db = request.app.state.service, request.app.state.db
    key = service.settings.tmdb_api_key.get_secret_value()
    if not key:
        raise HTTPException(404, "TMDB is not configured")
    snapshot = await db.snapshot("nuvio", member)
    item = next((entry for entry in (snapshot or {}).get("data", {}).get("history", [])
                 if entry.get("id") == item_id), None)
    if not item:
        raise HTTPException(404, "Watched item not found")
    identity = json.dumps([item_id, item.get("title"), item.get("content_type")], ensure_ascii=True)
    cache_key = "watch-poster:" + hashlib.sha256(identity.encode()).hexdigest()
    try:
        result = await discover.cached_lookup(db, cache_key,
                                             lambda: discover.watch_poster(request.app.state.client, key, item))
    except httpx.HTTPError as exc:
        logger.warning("TMDB poster lookup failed (%s)", type(exc).__name__)
        raise HTTPException(502, "Poster lookup failed") from exc
    if not result:
        raise HTTPException(404, "Poster not found")
    return RedirectResponse(result[0]["url"], status_code=307, headers={"Cache-Control": "private, max-age=86400"})


async def settings_context(request: Request, edit: int | None = None, **extra) -> dict:
    service, db = request.app.state.service, request.app.state.db
    settings = service.settings
    members = await db.get_members()
    editing = next((m for m in members if m.id == edit), None)
    rows = [{"id": m.id, "name": m.name, "color": m.color,
             "hardcover": mask(m.hardcover_token) or None, "nuvio": m.nuvio_profile_id,
             "komga": mask(m.komga_api_key) or None, "steam": m.steam_id,
             "has_hardcover": bool(m.hardcover_token), "has_komga": bool(m.komga_api_key)} for m in members]
    values = {f: getattr(settings, f) for f in SERVICE_FIELDS}
    secrets_set = {f: bool(values[f].get_secret_value()) for f in SECRET_FIELDS}
    plain = {f: v for f, v in values.items() if f not in SECRET_FIELDS}
    return {"request": request, "csrf": request.app.state.csrf, "values": plain, "secrets_set": secrets_set,
            "members": rows, "editing": next((r for r in rows if editing and r["id"] == editing.id), None),
            "default_color": DEFAULT_COLOR, "saved": request.query_params.get("saved"), "error": None, **extra}


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    edit = request.query_params.get("edit")
    return templates.TemplateResponse(
        request, "settings.html", await settings_context(request, int(edit) if edit and edit.isdigit() else None))


@app.post("/settings", response_class=HTMLResponse)
async def save_settings(request: Request):
    form = await read_form(request)
    service, db = request.app.state.service, request.app.state.db
    current = service.settings
    values: dict[str, str] = {}
    for field in SERVICE_FIELDS:
        old = getattr(current, field)
        if field == "digest_enabled":
            values[field] = "1" if form.get(field) else "0"
            continue
        if field in SECRET_FIELDS:
            old = old.get_secret_value()
            new = "" if form.get(f"clear_{field}") else (form.get(field, "") or old)
        else:
            new = form.get(field, "").strip()
            if field in ("digest_day", "digest_time"):
                new = new or old
        if field in URL_FIELDS and new:
            parsed = urlsplit(new)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return templates.TemplateResponse(
                    request, "settings.html",
                    await settings_context(request, error=f"{field.replace('_', ' ')} must be a valid http(s) URL."),
                    status_code=400)
        values[field] = new
    if values["digest_day"] not in DIGEST_DAYS or not TIME_RE.match(values["digest_time"]):
        return templates.TemplateResponse(
            request, "settings.html",
            await settings_context(request, error="Choose a valid digest day and time (HH:MM)."), status_code=400)
    changed = {f for f in SERVICE_FIELDS if values[f] != (getattr(current, f).get_secret_value()
                                                        if f in SECRET_FIELDS else getattr(current, f))}
    clear = {provider for provider, fields in GROUPS.items() if changed & set(fields)}
    async with service.lock:
        await db.save_service_settings(values, clear)
        service.settings = effective_settings(request.app.state.base_settings, values)
        request.app.state.service.update_status()
        request.app.state.service.reschedule_digest(request.app.state.scheduler)
    refresh_poll(request)
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings/members", response_class=HTMLResponse)
async def save_member(request: Request):
    form = await read_form(request)
    service, db = request.app.state.service, request.app.state.db

    async def fail(message: str, member_id: int | None):
        return templates.TemplateResponse(
            request, "settings.html", await settings_context(request, member_id, error=message), status_code=400)

    raw_id = form.get("id", "")
    member_id = int(raw_id) if raw_id.isdigit() else None
    name = form.get("name", "").strip()
    color = form.get("color", DEFAULT_COLOR).strip()
    profile = form.get("nuvio_profile_id", "").strip()
    if not 1 <= len(name) <= 40 or not name.isprintable():
        return await fail("Name must be 1-40 printable characters.", member_id)
    if not COLOR_RE.match(color):
        return await fail("Color must be a hex value like #3b82f6.", member_id)
    if profile and not PROFILE_RE.match(profile):
        return await fail("Nuvio profile ID must be a number.", member_id)
    steam_id = form.get("steam_id", "").strip()
    if steam_id and not STEAM_ID_RE.match(steam_id):
        return await fail("Steam ID must be the 17-digit SteamID64 (not the profile name).", member_id)
    if member_id is None and len(await db.get_members()) >= MAX_MEMBERS:
        return await fail(f"At most {MAX_MEMBERS} members are supported.", None)

    def secret(field: str) -> str | None:
        if form.get(f"clear_{field}"):
            return ""
        value = form.get(field, "").strip()
        if field == "hardcover_token" and value.lower().startswith("bearer "):
            value = value[7:].strip()
        return value or None

    member = Member(id=member_id, name=name, color=color.lower(), hardcover_token=secret("hardcover_token"),
                    nuvio_profile_id=profile or None, komga_api_key=secret("komga_api_key"),
                    steam_id=steam_id or None)
    try:
        await db.upsert_member(member)
    except MemberConflict as exc:
        return await fail(str(exc), member_id)
    except LookupError:
        raise HTTPException(404, "Member not found")
    async with service.lock:
        await service.reload_members()
    refresh_poll(request)
    return RedirectResponse("/settings?saved=1#members", status_code=303)


@app.delete("/settings/members/{member_id}")
async def delete_member(member_id: int, request: Request):
    if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), request.app.state.csrf):
        raise HTTPException(403, "Invalid CSRF token")
    service = request.app.state.service
    if not await request.app.state.db.delete_member(member_id):
        raise HTTPException(404, "Member not found")
    async with service.lock:
        await service.reload_members()
    return Response(status_code=204)


@app.get("/artwork/komga/{book_id}")
async def komga_artwork(book_id: str, request: Request):
    service = request.app.state.service
    settings = service.settings
    if not settings.komga_url:
        raise HTTPException(404)
    keys = []
    for member, row in (await request.app.state.db.snapshots()).get("komga", {}).items():
        data = row["data"]
        books = list(data.get("on_deck", [])) + [b for items in data.get("new_by_series", {}).values() for b in items]
        if any(b.get("id") == book_id for b in books):
            keys.append(next((m.komga_api_key for m in service.members if m.name == member), None))
    key = settings.komga_api_key.get_secret_value() or next((k for k in keys if k), "")
    if not keys or not key:
        raise HTTPException(404)
    url = f"{settings.komga_url.rstrip('/')}/api/v1/books/{quote(book_id, safe='')}/thumbnail"
    try:
        async with request.app.state.client.stream("GET", url, headers={"X-API-Key": key}) as response:
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if response.status_code != 200 or not content_type.startswith("image/"):
                raise HTTPException(404)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_ARTWORK_BYTES:
                    raise HTTPException(404)
    except httpx.HTTPError:
        raise HTTPException(502)
    return Response(bytes(body), media_type=content_type, headers={"Cache-Control": "no-store"})
