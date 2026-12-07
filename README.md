# Media Pulse

**One private dashboard for everything your household reads and watches, plus a Sunday evening digest.**

Media Pulse is a small, self-hosted service that pulls activity from three places and puts it in one view:

- 📚 **[Hardcover](https://hardcover.app)**: books you're reading and books you finished this week
- 🦸 **[Komga](https://komga.org)**: newly added comics (grouped by series) and your "On Deck" queue
- 🎬 **[Nuvio](https://nuvio.tv)**: what you've watched and what you're partway through

Everything is cached locally in SQLite, so the dashboard loads instantly. Every Sunday at 19:00 (Europe/London by default) it sends a Markdown summary of the past seven days to your [ntfy](https://ntfy.sh) topic.

## Features

- **Household members.** Add each person with their own colour, Hardcover token, Nuvio profile and optional Komga key. Filter the whole dashboard by person with one click, and see colour-coded badges on every card.
- **Visual dashboard.** Covers and posters, progress bars, a stats summary and a this-week activity feed in a responsive dark layout.
- **Sunday digest.** A push notification grouped by person: books finished, comics added, things watched.
- **Recommended next.** "Because Marc finished *Dune*…" suggestions from [TasteDive](https://tastedive.com) and [TMDB](https://www.themoviedb.org), with anything you've already read or watched filtered out. Optional, and works with either key alone.
- **Configure in the browser.** Add service details on the Settings page instead of editing files. Saved secrets are masked and never shown again.
- **Resilient syncing.** Polls every 15 minutes. A provider that is down or unconfigured is skipped without affecting the others, and Nuvio uses cursor-based delta pulls so events are never duplicated.
- **Optional webhook.** Post a short headline to a `ha-quip-engine` webhook after each digest.

## Tech stack

Python 3.12 · FastAPI · Uvicorn · httpx · APScheduler · aiosqlite · Jinja2 · Docker

## Contents

[Quick start](#quick-start) · [Configuration reference](#configuration-reference) · [Household members](#household-members) · [How syncing works](#how-syncing-works) · [Local development](#local-development)

## Quick start

1. Copy `.env.example` to `.env`. Never commit `.env`.
2. Run `docker compose up -d --build`.
3. Visit <http://127.0.0.1:8000/> and open **Settings** to configure services and notifications. The `/health` endpoint reports process health; `/api/status` exposes the same cached data and provider status as the dashboard.

The named `media-pulse-data` volume persists the SQLite database at `/data/media-pulse.sqlite3`. If replacing it with a bind mount, ensure the directory is writable by container UID 10001. Back up this volume to preserve cursors and activity.

## Configuration reference

All settings are optional except those needed for each integration. Partially configured providers are disabled. The dashboard starts without credentials and shows its provider status. Service and notification settings can be edited in the dashboard; changes persist in SQLite, take precedence over environment variables, and are applied without restarting. Empty password and token fields retain existing values; use the corresponding checkbox to remove a secret. Clearing a value in the form overrides an environment value, rather than reverting to it. Changing a provider's connection clears its cached snapshot and schedules a fresh poll; previously recorded activity remains in the database.

The database stores saved credentials **in plaintext**, so protect the database file, volume, and backups with appropriate filesystem permissions and encryption. The settings page never displays saved secrets. `TZ` and `DATABASE_PATH` remain environment-only settings.

| Variable | Description |
| --- | --- |
| `TZ` | IANA timezone for scheduling; defaults to `Europe/London`, including daylight-saving changes. |
| `DATABASE_PATH` | SQLite file path; defaults to `/data/media-pulse.sqlite3`. |
| `HARDCOVER_TOKEN`, `NUVIO_PROFILE_ID` | Only used to seed the default **Household** member on first start (when no members exist). Afterwards, manage tokens and profile IDs per member in **Settings → Household Members**. |
| `KOMGA_URL`, `KOMGA_API_KEY` | Komga base URL and the shared API key. |
| `NUVIO_EMAIL`, `NUVIO_PASSWORD`, `NUVIO_API_KEY` | Shared Nuvio credentials and public publishable API key. Obtain the public key from [Nuvio's API documentation](https://nuvio.tv/docs/server-api). Never use a service-role key. |
| `TASTEDIVE_API_KEY`, `TMDB_API_KEY` | Optional keys for the "Recommended next" dashboard section (also editable in Settings). Either one alone works: TMDB covers movies and shows only; TasteDive also covers books. |
| `NTFY_URL` | Full ntfy topic URL, e.g. `https://ntfy.example.com/my-private-topic`. An empty value disables the notification. |
| `NTFY_TOKEN` | Optional ntfy access token. |
| `QUIP_ENGINE_URL` | Optional webhook receiving `{"headline": "..."}` after ntfy succeeds. |

Use private topic names and secure networks. The dashboard and API have **no authentication**; Compose binds to loopback by default. Protect them with an authenticated reverse proxy before exposing them elsewhere. Credentials are only read server-side.

## Household members

Members (name, color, Hardcover token, Nuvio profile ID, optional Komga API key) are managed in **Settings → Household Members** and stored in SQLite. Hardcover tokens and Nuvio profile IDs are per member; Nuvio signs in once with the shared account and syncs each member's profile with its own delta cursor (`nuvio_history_<profile>`, `nuvio_progress_<profile>`), so Nuvio profile IDs must be unique. Saved tokens are shown masked; leave a field blank to keep it or tick its checkbox to remove it. Renaming a member keeps their history; deleting one deletes their cached data and activity.

Komga's "recently added" feed is shared and labelled **Household** (uses the global API key); a member's own Komga key, if set, adds their personal On Deck. Items on both lists can appear twice. The dashboard has filter pills (client-side) and member badges; the Sunday digest is grouped per member.

## How syncing works

- Hardcover finished reads are recorded by read ID and finish date. If a finished book has no dated reads, its `updated_at` is used as an approximation. Date-only finishes are interpreted as midnight UTC.
- Komga's latest books are grouped by series when their creation timestamps fall in the past seven days. On-deck items are displayed separately. This tracks additions, not comic reading history.
- Hardcover cover images are loaded from their HTTPS image URLs in your browser; the image host can see the request. Komga covers are fetched through Media Pulse so the API key stays on the server. Missing artwork falls back to title cards. Nuvio's sync records do not include artwork, so its cards use title placeholders.
- On the first Nuvio sync, the current history and progress cursors are captured *before* fetching snapshots, then deltas are applied. History is paginated; Nuvio's progress snapshot endpoint returns at most the latest 200 entries. Subsequent changes, including deletions, are applied via the two paginated delta streams. The client also supports the documented `watched_items` history RPC names when `watch_history` RPCs are unavailable. Playback progress is shown as returned; Nuvio does not provide a title in progress records, so content IDs are displayed. The profile/account scopes the saved cursors.
- Each successful provider sync atomically commits its snapshot, activity and cursors. A failed provider leaves its last good cache in place and does not stop other providers. Activity is deduplicated and retained in SQLite; the dashboard and digest select the preceding 168 hours.
- Jobs run in-process. Run **one** application instance / Uvicorn worker to avoid duplicate jobs and notifications. The scheduler has no persistent missed-job queue; if the service is down at the scheduled time, that digest is not sent. Notification errors are logged, and there is no automatic delivery retry.

## Local development

Python 3.12 or newer is required. Install with `pip install -e ".[test]"`, copy `.env.example` to `.env`, set `DATABASE_PATH` to a writable local file, then run `uvicorn app.main:app --reload`. Run `pytest` for the mocked provider and digest tests. Do not run reload or multiple workers in production because each process starts its own scheduler.
