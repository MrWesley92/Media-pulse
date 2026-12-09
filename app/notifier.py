from collections import Counter

import httpx

from app.config import Settings
from app.models import SHARED_MEMBER, Digest, WeeklyEvent

SECTIONS = (("finished", "Books finished"), ("reading_progress", "Reading progress"),
            ("added", "Comics added"), ("chapter_read", "Chapters read"),
            ("watched", "Watched"), ("played", "Played"))


def _summary(events: list[WeeklyEvent]) -> str:
    counts = Counter(event.kind for event in events)
    base = f"{counts['finished']} books finished, {counts['added']} comics added, {counts['watched']} watched"
    if counts["reading_progress"]:
        base += f", {counts['reading_progress']} reading updates"
    if counts["chapter_read"]:
        base += f", {counts['chapter_read']} chapters read"
    played = counts['played']
    return base + (f", {played} games played" if played else "")


def headline(digest: Digest) -> str:
    return _summary(digest.events)


def _line(value: str) -> str:
    # Titles and names come from upstream services or user input; keep each on one line.
    return value.replace("\r", " ").replace("\n", " ").strip()


def format_digest(digest: Digest) -> str:
    groups: dict[str, list[WeeklyEvent]] = {}
    for event in digest.events:
        groups.setdefault(event.member or SHARED_MEMBER, []).append(event)
    # Members appear in settings order, then any other names (e.g. the shared feed).
    names = list(digest.members) + sorted(name for name in groups if name not in digest.members)

    lines = ["# Media Pulse: your week", "", headline(digest)]
    for name in names:
        events = groups.get(name, [])
        lines.extend(["", f"## {_line(name)}", ""])
        if not events:
            lines.append("No activity this week.")
            continue
        lines.append(_summary(events))
        for kind, label in SECTIONS:
            items = [event for event in events if event.kind == kind]
            if items:
                lines.extend(["", f"### {label}"])
                for item in items:
                    detail = _line(item.detail)
                    lines.append(f"- {_line(item.title)}" + (f" — {detail}" if detail else ""))
    if not names:
        lines.extend(["", "No activity recorded this week."])
    return "\n".join(lines)


async def send_digest(client: httpx.AsyncClient, settings: Settings, digest: Digest) -> None:
    if not settings.ntfy_url:
        raise ValueError("NTFY_URL is not configured")
    headers = {"Title": "Media Pulse weekly digest", "Markdown": "yes", "Content-Type": "text/plain; charset=utf-8"}
    if settings.ntfy_token.get_secret_value():
        headers["Authorization"] = f"Bearer {settings.ntfy_token.get_secret_value()}"
    response = await client.post(settings.ntfy_url, content=format_digest(digest).encode("utf-8"), headers=headers)
    response.raise_for_status()
    if settings.quip_engine_url:
        response = await client.post(settings.quip_engine_url, json={"headline": headline(digest)})
        response.raise_for_status()
