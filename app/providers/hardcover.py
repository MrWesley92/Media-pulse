from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from app.db import Database
from app.models import Book, Member, ProviderResult, WeeklyEvent, parse_time
from app.providers import gather_members

URL = "https://api.hardcover.app/v1/graphql"
HISTORY_PAGE_SIZE = 100
QUERY = """
query MediaPulse($user: Int!, $since_date: date!, $since_time: timestamptz!) {
  current: user_books(where: {user_id: {_eq: $user}, status_id: {_eq: 2}}) {
    id updated_at book { title pages image { url } contributions { author { name } } }
    user_book_reads(order_by: {id: desc}, limit: 1) { id progress progress_pages finished_at }
  }
  finished: user_books(where: {user_id: {_eq: $user}, status_id: {_eq: 3},
    _or: [{user_book_reads: {finished_at: {_gte: $since_date}}}, {updated_at: {_gte: $since_time}}]}) {
    id updated_at book { title pages image { url } contributions { author { name } } }
    user_book_reads(order_by: {id: desc}) { id progress progress_pages finished_at }
  }
}
"""

HISTORY_QUERY = """
query DiscoverReadBooks($user: Int!, $limit: Int!, $offset: Int!) {
  user_books(where: {user_id: {_eq: $user}, status_id: {_eq: 3}},
    order_by: {id: asc}, limit: $limit, offset: $offset) {
    book { id title cached_similar_book_ids }
  }
}
"""

SIMILAR_QUERY = """
query DiscoverSimilarBooks($ids: [Int!]!) {
  books(where: {id: {_in: $ids}}) { id title description image { url } }
}
"""


async def graphql(client: httpx.AsyncClient, token: str, text: str, variables: dict | None = None) -> dict:
    response = await client.post(URL, headers={"Authorization": f"Bearer {token}"},
                                 json={"query": text, "variables": variables or {}})
    response.raise_for_status()
    data = response.json()
    if data.get("errors"):
        raise ValueError(f"Hardcover GraphQL errors: {data['errors']}")
    return data["data"]


async def fetch(client: httpx.AsyncClient, token: str, member: Member | None = None,
                db: Database | None = None) -> ProviderResult:
    name, color = (member.name, member.color) if member else ("", "")

    async def query(text: str, variables: dict | None = None) -> dict:
        return await graphql(client, token, text, variables)

    me = await query("query { me { id } }")
    user = me["me"][0]["id"]
    now = datetime.now(UTC)
    since = now - timedelta(days=7)
    data = await query(QUERY, {"user": user, "since_date": since.date().isoformat(), "since_time": since.isoformat()})
    now = datetime.now(UTC)

    def book(row: dict, read: dict | None = None) -> Book:
        metadata = row["book"]
        read = read or {}
        authors = [c["author"]["name"] for c in metadata.get("contributions", []) if c.get("author")]
        cover = (metadata.get("image") or {}).get("url")
        if cover:
            try:
                parsed = urlsplit(cover)
                if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                    cover = None
            except ValueError:
                cover = None
        return Book(id=str(row["id"]), title=metadata["title"], author=", ".join(dict.fromkeys(authors)),
                    pages=metadata.get("pages"), progress_pages=read.get("progress_pages"),
                    progress_percent=read.get("progress"), finished_at=parse_time(read.get("finished_at")),
                    cover_url=cover, member=name, member_color=color)

    current = [book(row, (row.get("user_book_reads") or [{}])[0]).model_dump(mode="json") for row in data["current"]]
    finished = []
    events = []
    for row in data["finished"]:
        reads = row.get("user_book_reads") or []
        candidates = [r for r in reads if r.get("finished_at")]
        if not candidates and row.get("updated_at"):
            candidates = [{"id": "updated", "finished_at": row["updated_at"]}]
        for read in candidates:
            item = book(row, read)
            if item.finished_at and since <= item.finished_at <= now:
                finished.append(item.model_dump(mode="json"))
                events.append(WeeklyEvent(key=f"hardcover:{user}:{row['id']}:{read['id']}:{item.finished_at.isoformat()}",
                                          provider="hardcover", kind="finished", timestamp=item.finished_at,
                                          title=item.title, detail=item.author, member=name, member_color=color))
    if db is not None:
        stored = await db.snapshot("hardcover", name)
        if stored is not None:
            previous = {item["id"]: item for item in stored["data"].get("currently_reading", [])}
            for item in current + finished:
                before = previous.get(item["id"], {}).get("progress_pages")
                after = item.get("progress_pages")
                if isinstance(before, int) and isinstance(after, int) and after > before:
                    events.append(WeeklyEvent(
                        key=f"hardcover:progress:{user}:{item['id']}:{now.isoformat()}",
                        provider="hardcover", kind="reading_progress", timestamp=now, title=item["title"],
                        detail=f"{after - before} pages read (page {after})", member=name, member_color=color))
    return ProviderResult(member=name, snapshot={"currently_reading": current, "recent_finishes": finished},
                          events=events)


async def discover_books(client: httpx.AsyncClient, token: str) -> list[dict]:
    user = (await graphql(client, token, "query { me { id } }"))["me"][0]["id"]
    history = []
    while True:
        rows = (await graphql(client, token, HISTORY_QUERY,
                              {"user": user, "limit": HISTORY_PAGE_SIZE, "offset": len(history)}))["user_books"]
        history.extend(rows)
        if len(rows) < HISTORY_PAGE_SIZE:
            break

    read_books = [row["book"] for row in history if row.get("book")]
    read_ids = {book["id"] for book in read_books}
    scores: dict[int, float] = {}
    seeds: dict[int, str] = {}
    for book in read_books:
        for rank, book_id in enumerate(book.get("cached_similar_book_ids") or []):
            if not isinstance(book_id, int) or isinstance(book_id, bool) or book_id in read_ids:
                continue
            scores[book_id] = scores.get(book_id, 0) + 1 / (rank + 1)
            seeds.setdefault(book_id, book["title"])
    ids = sorted(scores, key=lambda book_id: (-scores[book_id], book_id))[:100]
    books = (await graphql(client, token, SIMILAR_QUERY, {"ids": ids}))["books"] if ids else []
    by_id = {book["id"]: book for book in books}
    return [{"read_titles": [book["title"] for book in read_books],
             "items": [{"title": by_id[book_id]["title"], "medium": "book",
                        "description": by_id[book_id].get("description") or "",
                        "poster_url": (by_id[book_id].get("image") or {}).get("url"),
                        "seed_title": seeds[book_id]}
                       for book_id in ids if book_id in by_id and by_id[book_id].get("title")]}]


async def fetch_members(client: httpx.AsyncClient, members: list[Member],
                        db: Database | None = None) -> tuple[list[ProviderResult], list[str]]:
    """Fetch every member that has a Hardcover token, tagging results with that member."""
    return await gather_members([m for m in members if m.hardcover_token],
                                lambda member: fetch(client, member.hardcover_token, member, db))
