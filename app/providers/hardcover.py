from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import httpx

from app.models import Book, Member, ProviderResult, WeeklyEvent, parse_time
from app.providers import gather_members

URL = "https://api.hardcover.app/v1/graphql"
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


async def fetch(client: httpx.AsyncClient, token: str, member: Member | None = None) -> ProviderResult:
    name, color = (member.name, member.color) if member else ("", "")
    headers = {"Authorization": f"Bearer {token}"}

    async def query(text: str, variables: dict | None = None) -> dict:
        response = await client.post(URL, headers=headers, json={"query": text, "variables": variables or {}})
        response.raise_for_status()
        data = response.json()
        if data.get("errors"):
            raise ValueError(f"Hardcover GraphQL errors: {data['errors']}")
        return data["data"]

    me = await query("query { me { id } }")
    user = me["me"][0]["id"]
    now = datetime.now(UTC)
    since = now - timedelta(days=7)
    data = await query(QUERY, {"user": user, "since_date": since.date().isoformat(), "since_time": since.isoformat()})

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
    return ProviderResult(member=name, snapshot={"currently_reading": current, "recent_finishes": finished},
                          events=events)


async def fetch_members(client: httpx.AsyncClient, members: list[Member]) -> tuple[list[ProviderResult], list[str]]:
    """Fetch every member that has a Hardcover token, tagging results with that member."""
    return await gather_members([m for m in members if m.hardcover_token],
                                lambda member: fetch(client, member.hardcover_token, member))
