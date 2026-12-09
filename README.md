# Media Pulse

**One private dashboard for everything your household reads and watches, plus a weekly digest.**

Media Pulse is a small, self-hosted service that pulls activity from three places and puts it in one view:

- 📚 **[Hardcover](https://hardcover.app)**: books you're reading and books you finished this week
- 🦸 **[Komga](https://komga.org)**: newly added comics (grouped by series) and your "On Deck" queue
- 🎬 **[Nuvio](https://nuvio.tv)**: what you've watched and what you're partway through
- 🎮 **[Steam](https://store.steampowered.com)**: games played recently and playtime per day

The dashboard only shows the services you've connected, so you can use just one of them.

Everything is cached locally in SQLite, so the dashboard loads instantly. On the day and time you choose in Settings (Sunday 19:00 by default, in the server timezone, Europe/London unless `TZ` is set) it sends a Markdown summary of the past seven days to your [ntfy](https://ntfy.sh) topic.

## Features

- **Household members.** Add each person with their own colour, Hardcover token, Nuvio profile and optional Komga key. Filter the whole dashboard by person with one click, and see colour-coded badges on every card.
- **Visual dashboard.** Covers and posters, progress bars, a stats summary and a this-week activity feed in a responsive dark layout.
- **Reading activity.** The weekly feed and digest include Hardcover page progress detected between polls and completed Komga books or chapters, attributed to the linked member (or the shared Komga account).
- **Recently watched posters.** With a TMDB API key, watched titles use their TMDB or IMDb identifiers to find posters; other titles are searched by name. Poster lookups are cached for 24 hours. Without a key, or when no artwork is found, the title remains visible.
- **Weekly digest.** Pick the day and time in Settings, or switch it off. A push notification grouped by person: books finished, comics added, things watched, games played.
- **Recommended next.** "Because Marc finished *Dune*…" suggestions from [TasteDive](https://tastedive.com) and [TMDB](https://www.themoviedb.org), with anything you've already read or watched filtered out. Optional, and works with either key alone.
- **Configure in the browser.** Add service details on the Settings page instead of editing files. Saved secrets are masked and never shown again.
- **Resilient syncing.** Polls every 15 minutes. A provider that is down or unconfigured is skipped without affecting the others, and Nuvio uses cursor-based delta pulls so events are never duplicated.
- **Optional webhook.** Post a short headline to a `ha-quip-engine` webhook after each digest.

Hardcover page tracking starts after the first successful sync and records the time a change was detected; progress made between polls is combined. Komga reports when a book or chapter was marked complete, rather than individual page turns. Link a personal Komga API key to a household member for their reading activity.

## Tech stack

Python 3.12 · FastAPI · Uvicorn · httpx · APScheduler · aiosqlite · Jinja2 · Docker

## Contents

[Quick start](#quick-start) · [Configuration reference](#configuration-reference) · [Household members](#household-members) · [How syncing works](#how-syncing-works) · [Local development](#local-development)

## Quick start

[![Docker image](https://img.shields.io/badge/ghcr.io-mrwesley92%2Fmedia--pulse-blue?logo=docker)](https://github.com/MrWesley92/Media-pulse/pkgs/container/media-pulse)

No cloning, building or configuration files needed. The image is published publicly on the [GitHub Container Registry](https://github.com/MrWesley92/Media-pulse/pkgs/container/media-pulse) for `amd64` and `arm64`, so it runs on a typical home server or a Raspberry Pi. Save [`compose.yaml`](compose.yaml) on your server and start it:

```bash
curl -O https://raw.githubusercontent.com/MrWesley92/Media-pulse/main/compose.yaml
docker compose up -d
```

Or with plain Docker:

```bash
docker run -d --name media-pulse --restart unless-stopped -p 8642:8000 -v media-pulse-data:/data ghcr.io/mrwesley92/media-pulse:latest
```

Port 8642 already in use? Pick another with `MEDIA_PULSE_PORT=8080 docker compose up -d` (or put it in a `.env` file next to `compose.yaml`), or change the left side of `-p` for `docker run`, e.g. `-p 8080:8000`. Then browse to that port.

To update later: `docker compose pull && docker compose up -d`. To build from source instead, clone the repo and run `docker build -t media-pulse .`.

Then open `http://<server-ip>:8642/` and go to **Settings** to add your household members, services, API keys and `ntfy` topic. Settings take effect immediately and are saved in the data volume, so they survive restarts and rebuilds.

The named `media-pulse-data` volume holds the SQLite database at `/data/media-pulse.sqlite3`. If you use a bind mount instead, make the directory writable by container UID 10001. Back the volume up to keep your settings, sync cursors and activity history. `/health` reports process health; `/api/status` reports provider status.

Optional Compose variables, set in your shell or a `.env` file next to `compose.yaml`:

| Variable | Default | Description |
| --- | --- | --- |
| `TZ` | `Europe/London` | Timezone used for the digest schedule. |
| `MEDIA_PULSE_BIND` | `0.0.0.0` | Host address to publish on. Reachable from your LAN by default; use `127.0.0.1` to restrict it to the host machine. |
| `MEDIA_PULSE_PORT` | `8642` | Host port to publish on. Change it if 8642 is taken. |
| `MEDIA_PULSE_URL` | `http://localhost:8642` | Link Homepage uses for the tile. Set it to `http://<server-ip>:8642`. |
| `HOMEPAGE_SERVER` | `my-docker` | Name of your Docker server in Homepage's `docker.yaml`. |
| `HOMEPAGE_GROUP` | `Media` | Homepage group the tile is placed in. |

### Homepage

The compose file includes [Homepage](https://gethomepage.dev) labels, so if Homepage is running on the same Docker host with its Docker integration enabled, a Media Pulse tile appears automatically with no YAML editing. Set `MEDIA_PULSE_URL` and, if your server isn't called `my-docker` in Homepage's `docker.yaml`, `HOMEPAGE_SERVER`. Without Homepage the labels do nothing.

## Configuration reference

Everything is configured on the Settings page; the environment variables below are optional and only useful for pre-seeding a headless or scripted install. Values saved in Settings take precedence over environment variables and apply without a restart. Empty password and token fields keep their stored value; tick the matching checkbox to remove a secret. Changing a provider's connection clears its cached snapshot and schedules a fresh poll; recorded activity is kept. Partially configured providers are skipped, and the dashboard shows only connected services.

The database stores saved credentials **in plaintext**, so protect the data volume and its backups with appropriate permissions and encryption. The settings page never displays saved secrets.

To pass any of these to Compose, add them under `environment:` in `compose.yaml`.

| Variable | Description |
| --- | --- |
| `TZ` | IANA timezone for scheduling; defaults to `Europe/London`, including daylight-saving changes. |
| `DATABASE_PATH` | SQLite file path; defaults to `/data/media-pulse.sqlite3`. |
| `HARDCOVER_TOKEN`, `NUVIO_PROFILE_ID` | Only used to seed the default **Household** member on first start (when no members exist). Afterwards, manage tokens and profile IDs per member in **Settings ? Household Members**. |
| `STEAM_API_KEY` | Steam Web API key from <https://steamcommunity.com/dev/apikey>. Each member also needs a 17-digit SteamID64. |
| `KOMGA_URL`, `KOMGA_API_KEY` | Komga base URL and the shared API key. |
| `NUVIO_EMAIL`, `NUVIO_PASSWORD`, `NUVIO_API_KEY` | Shared Nuvio credentials and public publishable API key. Obtain the public key from [Nuvio's API documentation](https://nuvio.tv/docs/server-api). Never use a service-role key. |
| `TASTEDIVE_API_KEY`, `TMDB_API_KEY` | Optional keys for the "Recommended next" section. Either one alone works: TMDB covers movies and shows only; TasteDive also covers books. |
| `NTFY_URL` | Full ntfy topic URL, e.g. `https://ntfy.example.com/my-private-topic`. An empty value disables the notification. |
| `NTFY_TOKEN` | Optional ntfy access token. |
| `QUIP_ENGINE_URL` | Optional webhook receiving `{"headline": "..."}` after ntfy succeeds. |

Use private topic names and secure networks. The dashboard and API have **no authentication**, so it is published on your LAN by default. Keep it on a trusted network, never port-forward it to the internet, and put an authenticated reverse proxy in front of it if you need remote access. Set `MEDIA_PULSE_BIND=127.0.0.1` to restrict it to the host machine. Credentials are only read server-side.

## Household members

Members (name, color, Hardcover token, Nuvio profile ID, optional Komga API key, optional Steam ID) are managed in **Settings → Household Members** and stored in SQLite. Hardcover tokens and Nuvio profile IDs are per member; Nuvio signs in once with the shared account and syncs each member's profile with its own delta cursor (`nuvio_history_<profile>`, `nuvio_progress_<profile>`), so Nuvio profile IDs must be unique. Saved tokens are shown masked; leave a field blank to keep it or tick its checkbox to remove it. Renaming a member keeps their history; deleting one deletes their cached data and activity.

Komga's "recently added" feed is shared and labelled **Household** (uses the global API key); a member's own Komga key, if set, adds their personal On Deck. Items on both lists can appear twice. The dashboard has filter pills (client-side) and member badges; the weekly digest is grouped per member.

## How syncing works

- **Recommended next** uses each connected member's complete Hardcover read history to rank similar books, and up to three recent finished or watched items from the past seven days as seeds for TasteDive and/or TMDB. It excludes books already read, current books, known watched titles, and shared Komga titles. Hardcover results and other recommendations are cached for 24 hours. Books, TV and movies each have their own horizontally scrollable row; member filters also apply. The same data is available at `GET /api/discover?member=<name>&medium=all|book|movie|show`. A Hardcover token is sufficient for book recommendations; TasteDive and TMDB keys remain optional.

- Steam only reports lifetime and last-two-weeks playtime, so daily "played" activity is derived from the change between polls. The first sync only records a baseline (no activity appears for it), and playtime shows up after the game closes. A member's Steam *game details* must be public, otherwise Steam returns nothing. Cover art is loaded in your browser from Steam's CDN. Only SteamID64 values are accepted; look yours up at <https://steamid.io>.

- Hardcover finished reads are recorded by read ID and finish date. If a finished book has no dated reads, its `updated_at` is used as an approximation. Date-only finishes are interpreted as midnight UTC.
- Komga's latest books are grouped by series when their creation timestamps fall in the past seven days. On-deck items are displayed separately. This tracks additions, not comic reading history.
- Hardcover cover images are loaded from their HTTPS image URLs in your browser; the image host can see the request. Komga covers are fetched through Media Pulse so the API key stays on the server. Missing artwork falls back to title cards. Nuvio's sync records do not include artwork, so its cards use title placeholders.
- On the first Nuvio sync, the current history and progress cursors are captured *before* fetching snapshots, then deltas are applied. History is paginated; Nuvio's progress snapshot endpoint returns at most the latest 200 entries. Subsequent changes, including deletions, are applied via the two paginated delta streams. The client also supports the documented `watched_items` history RPC names when `watch_history` RPCs are unavailable. Playback progress is shown as returned; Nuvio does not provide a title in progress records, so content IDs are displayed. The profile/account scopes the saved cursors.
- Each successful provider sync atomically commits its snapshot, activity and cursors. A failed provider leaves its last good cache in place and does not stop other providers. Activity is deduplicated and retained in SQLite; the dashboard and digest select the preceding 168 hours.
- Jobs run in-process. Run **one** application instance / Uvicorn worker to avoid duplicate jobs and notifications. The scheduler has no persistent missed-job queue; if the service is down at the scheduled time, that digest is not sent. Notification errors are logged, and there is no automatic delivery retry.

## Local development

Python 3.12 or newer is required. Install with `pip install -e ".[test]"`, set `DATABASE_PATH` to a writable local file (for example `./data/media-pulse.sqlite3`), then run `uvicorn app.main:app --reload`. Run `pytest` for the mocked provider and digest tests. Do not run reload or multiple workers in production because each process starts its own scheduler.
