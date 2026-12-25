# Architecture

A fast map of how Deduparr is built, for finding the right place in the code.
The rules for changing it are in [AGENTS.md](AGENTS.md). Update this file when a
boundary, a stage or a real service's behaviour it describes changes.

Deduparr is a duplicate media management system for the *arr ecosystem (Plex/Jellyfin/Radarr/Sonarr/qBittorrent). It detects duplicate movies/episodes, scores them by quality, and safely removes lower-quality versions across all services.

**Tech Stack:**
- Backend: Python 3.15 + FastAPI + SQLAlchemy (async)
- Frontend: React 19 + TypeScript + Vite + TailwindCSS
- Database: SQLite (default) or PostgreSQL
- Deployment: Docker multi-stage builds

The main paths, with services named by their folder or file under
`backend/app/services/`:

```mermaid
flowchart LR
    UI["React UI"] -->|"/api"| Routes["api/routes"]

    subgraph Backend
        Routes --> Scan["scan"]
        Routes --> Deletion["deletion"]
        Scheduler["scheduler.py"] --> Scan
        Scheduler --> Deletion
        Scan --> MediaServer["media_server"]
        Scan --> Arr["arr"]
        Deletion --> MediaServer
        Deletion --> Arr
        Deletion --> Download["download"]
    end

    Backend --> Database[("SQLite or PostgreSQL")]
    MediaServer --> Plex["Plex, at its URL or through plex.tv"]
    MediaServer --> Jellyfin["Jellyfin"]
    MediaServer -->|"probes"| Files[("Media files")]
    Deletion -->|"deletes"| Files
    Arr --> Radarr["Radarr"]
    Arr --> Sonarr["Sonarr"]
    Download --> QBittorrent["qBittorrent"]
```

## Backend

### Async first

All database operations use async/await. Database sessions via `AsyncSession`, models inherit from `Base`, and the engine is `create_async_engine`. When writing new endpoints or services:

```python
async def get_db():
    async with AsyncSessionLocal() as session:
        yield session

# In endpoints
async def endpoint(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Model))
```

### Media Servers

Deduparr reads libraries from Plex, Jellyfin, or both at once. Everything above
`app/services/media_server/` works against one contract and never touches a
server SDK, except the setup wizard, which lists Plex libraries through
`PlexService` (`setup_service.get_plex_libraries`):

- `base.py` - the `MediaServer` protocol and `DuplicateGroup`, which carries an
  item id, a title and the `MediaMetadata` of each file
- `plex_adapter.py` / `jellyfin_adapter.py` - one per server
- `file_probe.py` - sample detection and video extensions, which both adapters
  and the disk scanner share, and the stat/inode probe (`probe_file`) the
  adapters use
- `__init__.py` - `get_media_servers(db)`, and `selected_libraries()` for the
  per-server `plex_libraries` / `jellyfin_libraries` selection

**A server counts as configured when its credentials are present**, so there is
no separate "which server" setting to drift out of step. Duplicate sets are
keyed on `(media_server, item_id)`: the same title on both servers stays two
sets, and one server's scan never discards the other's findings. A server's
pending sets go once it is no longer set up: at a Plex logout, when Jellyfin's
URL is emptied, or at the next scan.

Authentication is deliberately outside the protocol, because the two differ:

- **Plex** uses the plex.tv OAuth PIN flow described below
- **Jellyfin** uses a server URL and an API key, which **must belong to an
  administrator** - library paths and scan triggers are admin-only endpoints,
  and item queries need a user id only an admin key can look up

The Jellyfin adapter uses the official `jellyfin-apiclient-python` SDK. That
SDK is synchronous, so every call goes through `asyncio.to_thread`. Two of its
quirks are worth knowing: `get_system_info()` reads `System/Configuration` and
carries no version (`get_system_info_new()` reads `System/Info`), and Jellyfin
routes and binds query parameters case-insensitively, which the SDK relies on.
`authenticate()` does not raise on a rejected key: the server entry keeps its
`Id` and has no `AccessToken`, while an unreachable server has no `Id` at all.
The SDK has no call for `POST /Library/Media/Updated`, which reports a path as
deleted, so the adapter sends it through the SDK's own `_post`; Jellyfin batches
these and drops the file about a minute later.

A duplicate on Jellyfin is an item with more than one `MediaSource`. Jellyfin
reports no resolution label, so the scoring engine derives it from the height.
Plex lists a file with two episodes under both. Jellyfin lists it as a version of
the first one only, and that version's own item says where it ends
(`IndexNumberEnd`).

`e2e/fake-jellyfin/` is a stand-in server so the suite can drive the adapter
without a Jellyfin install; demo.jellyfin.org is a real one to check against.

### Plex OAuth Authentication Flow

Unlike typical Plex integrations using manual X-Plex-Token entry, this project gets its token from **plex.tv OAuth with PIN login ONLY**:

```mermaid
sequenceDiagram
    actor User
    participant Wizard as Setup wizard
    participant Backend
    participant PlexTv as plex.tv

    Wizard->>Backend: PlexAuthService.initiate_auth()
    Backend->>PlexTv: POST /api/v2/pins
    PlexTv-->>Backend: PIN id and code
    Backend-->>Wizard: PIN id and OAuth URL
    Wizard->>User: Opens the OAuth URL
    User->>PlexTv: Signs in and authorizes
    loop Until authorized
        Wizard->>Backend: PlexAuthService.check_auth(pin_id)
        Backend->>PlexTv: GET /api/v2/pins/{pin_id}
        PlexTv-->>Backend: authToken, once authorized
        Backend-->>Wizard: The token, encrypted
    end
    Wizard->>Backend: PlexAuthService.get_servers(token)
    Backend-->>Wizard: The account's servers, for the user to pick one
    Wizard->>Backend: POST /api/setup/save
    Note over Backend: Stored in Config:<br/>plex_auth_token, plex_server_name
```

`PlexService` reads the token back on demand to connect to the server: at
`plex_server_url` when one is set in Settings, so that a scan and a deletion ask
plex.tv nothing, or else through plex.tv, which lists the server's addresses and
relays it when none answers. The setup wizard always goes through plex.tv, and
forgets the URL when it saves Plex. A connection test sends the stored token only to the stored URL.

**Security Features:**
- **Encrypted secrets**: tokens, API keys and passwords are stored encrypted with Fernet (`cryptography`), under a key derived from the key file; startup converts older signed or plain values. The API returns a set secret only as `SECRET_MASK`, and sending the mask or a blank back keeps the stored one, until its service is disconnected by emptying the URL. A connection test sends a stored secret only to the server stored with it
- **File-based key**: stored in `/app/data/.encryption_key` (separate from database). Losing it loses the secrets, which are then entered again. Deduparr does not start when it can neither read nor create it
- **No CORS**: the frontend is same-origin, so another site in the browser cannot call the API; there is still no login
- **Secure Logging**: secrets are never logged, not even in part; a logging filter masks known patterns

**Critical:** 
- For **Plex**, never support manual token entry - OAuth only. The optional
  server URL says where the server is, not who signs in. This rule is specific
  to Plex; Jellyfin is configured with a URL and an admin API key, which is the
  only thing it offers.
- Always authenticate via plex.tv token first
- Tokens/API keys are encrypted using `services/shared/security.py`
- Use `get_token_manager()` for encrypting and reading back secrets (`encrypt()`/`decrypt()`; works for any service)
- The key file is at `/app/data/.encryption_key` (auto-generated, persists via Docker volume)
- `security.py` is service-agnostic - use it for Plex, Radarr, Sonarr, qBittorrent, etc.

### Database Models Structure

The schema is owned by **Alembic** (`backend/alembic/`), applied on startup by
`init_db()`. A model change reaches it as described in
[Database Migrations](AGENTS.md#database-migrations).

Five core models, with the columns that explain how they fit together:

```mermaid
erDiagram
    DuplicateSet ||--o{ DuplicateFile : files
    DuplicateFile ||--o{ DeletionHistory : deletion_history

    DuplicateSet {
        string media_server
        string item_id "stored as plex_item_id"
        string title
        enum media_type
        enum status
    }
    DuplicateFile {
        int set_id FK
        text file_path
        bigint file_size
        int score
        bool keep
    }
    DeletionHistory {
        int duplicate_file_id FK
        bool deleted_from_arr
        bool deleted_from_qbit
        bool deleted_from_disk
        bool media_server_refreshed "stored as plex_refreshed"
        text error
    }
    ScoringRule {
        enum rule_type
        text pattern
        int score_modifier
        bool enabled
    }
    Config {
        string key
        text value
    }
```

- `DuplicateSet`: `media_server` + `item_id` say which server reported it and its
  id there
- `DuplicateFile`: its `deletion_history` is a list, but the pipeline keeps one
  row per file
- `DeletionHistory`: tracks the stages of a deletion. `media_server_refreshed`
  records the final one for whichever server owns the set
- `ScoringRule`: user-defined regex patterns for scoring
- `Config`: key-value settings store

The two columns stored under another name keep their 0.5.7 names.

All models use timezone-aware UTC timestamps via `datetime.now(timezone.utc)`. Enums defined as `str, enum.Enum` for JSON serialization.

### Multi-Stage Deletion Pipeline

One deletion runs at a time, behind `deletion_lock`: a set's deletion or Delete
All requested while another runs gets a 409, and the scheduled deletion waits.
Two running together would both work through the same set, deleting and
recording each of its files twice.

A scan holds `deletion_lock` too, as it stores what it read minutes before, once every
server and *arr has answered. While a scan or a deletion runs, whatever else changes
the sets gets a 409: a deletion, a change of what to keep, a Plex logout and
disconnecting Jellyfin. A scan waits for a deletion, and the scheduled deletion for a
scan.

`DeletionPipeline` (`services/deletion/pipeline.py`) works through a set like
this:

```mermaid
flowchart TD
    Set["Delete a duplicate set"] --> Kept{"Before each file: is every kept file on disk<br/>as scanned and not at the path of this one, and<br/>no file to delete there with another size?"}
    Kept -->|"No: leave the file"| Pending["Report an error,<br/>the set stays PENDING for a retry"]
    Kept -->|Yes| Stages

    subgraph Stages["For each file not kept and not deleted yet"]
        direction LR
        Arr["1. deleted_from_arr"] --> Qbit["2. deleted_from_qbit"]
        Qbit --> Disk["3. deleted_from_disk"]
        Disk --> Refresh["4. media_server_refreshed"]
    end

    Stages --> Rescan["If it deleted any file, the *arr rescans once for the set"]
    Rescan --> Every{"Is every file deleted?"}
    Every -->|No| Pending
    Every -->|Yes| Processed["The set is PROCESSED"]
```

Each file goes through these stages, tracked in `DeletionHistory`. The app takes
other requests while it waits for a slow media server. So nothing is left
uncommitted meanwhile, as SQLite lets nobody else write while a write is open, and
a change of what to keep is refused until the run is done.

1. `deleted_from_arr`: delete through Radarr/Sonarr, which removes the file
2. `deleted_from_qbit`: remove the torrent holding the file, with its data -
   unless it holds other videos (a season pack), or a kept file, by its path or,
   as the *arr can rename a file on import, by its size
3. `deleted_from_disk`: delete the file if still on disk, then the side files
   named after it (.nfo, subtitles, artwork), and the release's
   Sample/Subs/Proof/Extras folders once no other video shares the directory,
   then the folders left empty - up to the library folder the media server
   reports, never it, and none when the server cannot list its libraries. An
   Extras folder in the library folder itself is a series and stays, as does one
   with a kept file in it
4. `media_server_refreshed`: refresh the item on the server that reported it.
   Every other configured server is told the file's path is gone, as Plex and
   Jellyfin over the same media both list it, as a duplicate or as an item of
   its own: Plex scans that folder in the library holding it, and Jellyfin gets
   `POST /Library/Media/Updated`. The path is the one the reporting server uses,
   as the keep toggle between two sets assumes too

Once every file of the set is done, and if any was deleted, the *arr rescans
once for the set: `RescanMovie`/`RescanSeries` re-reads the item from disk,
importing the kept file - or the whole library when the *arr tracks neither
file, as it may hold one under its own mount. A kept file directly in a root
folder cannot be imported, nor one in a folder that no path mapping or root
folder of the *arr covers; it is never moved, and the result says so.

Plex and Jellyfin list the same files as two sets, each with its own choice of
what to keep. So a file is only deleted while every file its set keeps is on disk
with the size the scan saw, and none of them is at its path through a link. Nor is
anything deleted when one of the set's files to delete is there with another size, as
a better file can have taken its place. A keep
toggle reaches the same file in the other server's pending set, and a file both list
counts once. A file the other set already deleted is not an error, and a
hardlink frees nothing while another link stays, so a set reports what it really
reclaimed.

Each episode has a set of its own, but a file with several goes for all of them
at once. So the scan ends by marking it Keep in every pending set when one of them
keeps it, or when one of its episodes has no other copy on disk that stays. Two
servers can list it by other paths, so it goes by where links lead.

A file is only ever identified by more than its name, since other titles share
names like `S01E01.mkv`: on disk only by the media server's path, as a scan
leaves out a title with a file that is not there; in qBittorrent by full path,
or by name and size. A file counts as deleted only once it is gone from
disk; anything less is an error and the set stays pending for a retry. The
dashboard counts deletions the same way (`DeletionHistory.is_complete`).

## Integration Points

### Plex API (`plexapi`)

- OAuth PIN through plex.tv's `/api/v2/pins` (with `requests`), then `MyPlexAccount`
- Server connection via `account.resource(name).connect()`, or `PlexServer(url, token)`
  when a server URL is set. The first can take half a minute, so a deletion run keeps
  its connection until it is lost
- `plexapi` and `requests` are synchronous, so every call goes through `asyncio.to_thread`
- Logging out revokes the token with `account.signout()`. Only that sign-in ends:
  the account's other tokens keep working
- Media objects: `Movie`, `Show`, `Episode` with nested `.media[0].parts[0]`
- Scan a library with `library.update()`, or one folder with `library.update(path=...)`. An item's
  `refresh()` only re-reads its metadata: a deleted file stays listed as a version until a scan, and
  Plex's defaults start none, so a deletion scans the item's folders

### *arr APIs (httpx-based clients)

**Direct httpx implementation** (migrated from PyArr):
- **RadarrClient** (`app.services.arr.client.RadarrClient`): Radarr API v3 client
- **SonarrClient** (`app.services.arr.client.SonarrClient`): Sonarr API v3 client
- Both use `httpx.AsyncClient` for async HTTP requests
- With path mappings set (`app.services.arr.path_mapping.PathMapper`), the
  client translates every path it exchanges with the *arr, so the code above it
  works with the paths the media server reports
- Errors raise `ArrClientError` or a subclass: `ArrConnectionError` (unreachable,
  timeout), `ArrAuthError` (401/403), `ArrNotFoundError` (404)
- API keys stored in `Config` model (encrypted)
- Responses are typed with the TypedDicts in `client.py` (`MediaItem`,
  `ArrFile`, `Episode`, `QualityProfile`, ...) for the fields Deduparr reads
- Key methods:
  - `get_system_status()`: Get version/status info
  - `get_movie()` / `get_series()`: One item by ID, or all of them
  - `get_root_folder()`: Get configured root folders
  - `delete_movie_file()` / `delete_episode_file()`: Delete files
  - `post_command()`: Execute commands (RescanMovie, RescanSeries)
  - `update_movie()` / `update_series()`: Send an item back changed, e.g. a new path

Behaviour read from Radarr's and Sonarr's source and their real APIs, which
Deduparr relies on:
- A delete answers 200 with an empty body, not JSON.
- `/manualimport` with the item's id answers "Unknown" for a file not imported
  yet, and Sonarr gives no quality at all without it; `/parse?title=<file name>`
  reads the quality and custom formats on both. It guesses the resolution a name
  leaves out (720p for `Film (2020).mkv`), where an import takes the file's own.
- Sonarr's episode files do not name their episodes.
- `/parse` scores custom formats by the profile of the item its title matches,
  and gives 0 when none does; the custom formats themselves do not need an item.
- `RescanMovie`/`RescanSeries` re-read one item from disk, or every item when
  given no id.
- `DownloadedMoviesScan`/`DownloadedEpisodesScan` refuse a folder that belongs
  to an item, and read any other folder's name as a title ("Unknown Movie").
- `RefreshMovie`/`RefreshSeries` re-read the disk only as the *arr's "Rescan
  after refresh" setting allows; commands sent through the API count as manual.
- Identical queued commands are merged into one.
- Root folders are stored with a trailing `/`, and a root folder can never be
  an item's path.

**Usage Pattern:**
```python
from app.services.arr.client import RadarrClient, ArrClientError

client = RadarrClient(base_url="http://localhost:7878", api_key="xxx")
try:
    movies = await client.get_movie()
    await client.post_command("RescanMovie", movieId=movies[0]["id"])
except ArrClientError as e:
    logger.error(f"Radarr API error: {e}")
```

### qBittorrent (`qbittorrent-api`)

`QBittorrentService` (`services/download/qbittorrent_service.py`) finds the
torrent holding a file and removes it by hash; the deletion pipeline above says
when. `qbittorrent-api` is synchronous, so every call goes through
`asyncio.to_thread`. It sends `hash` in the POST form, encodes booleans as
`"True"`, and raises `LoginFailed` with no message; the stand-in mirrors this.
