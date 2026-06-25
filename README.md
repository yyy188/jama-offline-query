# jama-query

A two-layer Jama Connect query system:

1. **`server/`** — a Python HTTP service (standard library only) that holds the
   credentials + local SQLite caches, exposes a **read-only QUERY surface** (zero
   sync, zero Jama API calls) and an **ADMIN surface** (login / init / rebuild /
   update as async jobs + ops commands).
2. **`jama_query_skill/`** — a query-only client (`jama_query.py` + `SKILL.md`) that talks to
   the service. It has **no** login/init/update subcommands — read-only by
   construction.

> ⚠️ **Hard rule (see `AGENTS.md`):** NEVER create/modify/delete any data on Jama
> online services. All Jama REST calls are `GET` only (the sole exception is the
> OAuth `POST /rest/oauth/token` for a client_credentials token). The codebase is
> read-only against Jama by construction — every Jama call goes through the single
> entry point `server/jama_client.api_get`.

## Design principle: query ≠ sync

Queries **never sync**. A query reads the local cache; if the cache (or vector
index) is missing/corrupt it returns **HTTP 409 with an actionable hint** (the exact
`init`/`update` command to run) — it never silently kicks off a long build. Freshness
is the operator's responsibility, via explicit `init`/`update`. Each query response
carries a `cache.last_sync_at` so callers know how stale the data is.

## Quick start (resident service + auto-sync)

The service is **resident**: start it once, then manage everything (login, init,
sync schedule) at runtime over HTTP — no restart needed. A background scheduler
keeps caches fresh on a per-project cycle.

```bash
# 1. Log in once (validates by fetching a token; saved to a user-level file)
python -m server admin login --base https://example.jamacloud.com \
    --client-id <ID> --client-secret <SECRET>

# 2. Find a project id
python -m server admin projects --name myproject

# 3. Build the cache for a project (first time; ~seconds to minutes)
python -m server admin init --project 12345            # add --no-vectors to skip the vector index

# 4. Start the HTTP service (resident; scheduler starts with it)
python -m server serve                                 # http://127.0.0.1:8787

# 5. Enable auto-sync for the project (per-project interval; default 1h)
python -m server admin sync-set --project 12345 --enabled true --interval 3600 --no-vectors true

# 6. Query anytime (skill client or any HTTP client) — reads the fresh cache
python jama_query_skill/jama_query.py search --project 12345 --keyword upload --type REQ
python jama_query_skill/jama_query.py query  --project 12345 --sql "SELECT typeKey, COUNT(*) c FROM items GROUP BY typeKey"
```

The scheduler scans every 30s (`SYNC_TICK`); for each project whose auto-sync is
enabled and whose interval has elapsed, it submits an incremental-sync job. While a
project is syncing, **only that project's** queries return 503 (others stay
queryable); `status` stays available for liveness checks. Not logged in → the
scheduler skips that round and retries next tick. A failed sync is recorded and
retried next interval (no auto-pause).

## Architecture

```
┌─────────────────────┐   HTTP (query surface, read-only)  ┌──────────────────────────┐
│  jama_query_skill/jama_query   │ ─────────────────────────────────▶ │  server (HTTP service)   │
│  (no creds, no build)│  GET  /api/projects               │  query surface: 0 sync   │
└─────────────────────┘  POST /api/projects/:p/search     │  admin surface: jobs     │
                          POST /api/projects/:p/query      │  auth + ops + vectors     │
┌─────────────────────┐   HTTP (admin surface)             │  SQLite cache + vectors  │
│  operator (CLI)     │ ─────────────────────────────────▶ │                          │
│  python -m server   │  POST /api/admin/.../init          │  ──────▶ Jama REST (GET) │
│  admin <cmd>        │  GET  /api/admin/jobs/:id          │        (build/update)    │
└─────────────────────┘                                    └──────────────────────────┘
```

The full API surface and ops commands are documented inline below. (A separate
`DESIGN.md` is referenced by older comments but is not shipped with this repo;
treat this README as the authoritative design reference.)

## Query surface (read-only, zero sync)

| Method | Path | Purpose |
|--------|------|---------|
| GET  | `/api/projects?name=REGEX` | list Jama projects (lightweight reference query) |
| GET  | `/api/projects/:p/status` | cache metadata (items, last_sync, watermark) |
| GET  | `/api/projects/:p/items` | filter items (keyword/type/dates/top/offset) |
| POST | `/api/projects/:p/search` | hybrid: FTS5/BM25 + LIKE + semantic (RRF-fused) |
| POST | `/api/projects/:p/semantic` | pure vector (meaning-based) search |
| POST | `/api/projects/:p/query` | read-only SQL (SELECT/WITH only) |

Errors → HTTP 409 with `{error, message, hint}` (e.g. `no_cache` → hint to `init`).

## Admin / auth / ops surface

Auth: `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/status`.

Long builds (init/rebuild/update) are **async jobs**: `POST` returns `{job_id}`,
poll with `GET /api/admin/jobs/:id` (progress: done/total/pct/label).

Ops commands (CLI only, see DESIGN.md §六): `doctor`, `cache verify/inspect/cleanup`,
`vectors status/build/rebuild/purge`, `deps install`, `model download/purge`,
`jobs list/cancel/purge`. `GET /api/health` and `GET /api/config` are exposed over HTTP.

## Auto-sync schedule (resident scheduler)

The scheduler runs as a daemon thread inside `serve`. Configure per-project over HTTP
or the `sync-*` CLI (these talk to the running service):

| Command | Purpose |
|---------|---------|
| `sync-list` | all projects' schedule status (enabled/interval/last_sync/next_sync/syncing) |
| `sync-show --project P` | one project's status |
| `sync-set --project P [--enabled b] [--interval S] [--no-vectors b] [--prune b]` | update config |
| `sync-run --project P` | trigger an immediate sync (ignores the interval) |
| `sync-remove --project P` | drop the schedule entry |

HTTP equivalents: `GET /api/admin/sync`, `GET/POST/DELETE /api/admin/sync/:p`,
`POST /api/admin/sync/:p/run`. Config persists to `schedule.json` in the data dir;
purging a project's cache also drops its schedule.

Defaults: interval 3600s (`SYNC_DEFAULT_INTERVAL`), floor 300s (`SYNC_MIN_INTERVAL`),
scan tick 30s (`SYNC_TICK`). A project is auto-synced only if it has a present cache
and `enabled=true`. The scheduler reuses the same sync path as a manual `update`
(`cache.sync_project`) and the jobs per-project lock, so a project is never synced
concurrently with itself.

## Optional vector search

Semantic search needs `fastembed` + `sqlite-vec` + a one-time ~210MB model
(`BAAI/bge-base-en-v1.5`). `init`/`update` build the index by default; pass
`--no-vectors` (or `no_vectors:true`) to skip. China-mirror-first download with a
live speed test. Without the index, `search`/`semantic` return 409 `no_vector_index`.

## Storage

Per-user data dir (`JAMA_OFFLINE_DIR` overrides; default `%LOCALAPPDATA%\jama-offline`
on Windows): `jama-proj-<id>.db` (main cache), `jama-proj-<id>.vec.db` (vectors),
`credentials.json`, `models/`. All git-ignored.

## Admin GUI (tkinter, pure standard library)

`admin_ui/` is a tkinter management console (`pythonw -m admin_ui` or double-click
`admin_ui.pyw`, no console window) that covers the **full admin surface** and adds
**auto-monitoring** of service + project state.

- **Auto-launches the service.** On startup it probes `GET /api/health`; if
  unreachable it spawns `python -m server serve` as a child process (logs to
  `admin_ui_server.log` in the data dir) and waits for readiness. A pre-existing
  service is reused, not duplicated. The child is stopped on GUI exit only if the
  GUI started it.
- **Manual start / stop.** The toolbar has 「启动服务」 / 「关闭服务」 buttons to
  explicitly control the service. 「关闭服务」 force-stops the service via
  `POST /api/admin/shutdown` — the service exits itself, so this works whether
  the GUI launched it OR it was started externally (another terminal's
  `python -m server serve`); there's no PID to track. (Falls back to terminating
  a child process the GUI owns only if the service is frozen and can't answer
  HTTP.) The monitor keeps polling, so the banner flips to offline the moment
  the service is gone and back to online when it returns.
- **Auto-monitor + alerts.** A daemon thread polls `health` + `admin/sync` +
  `admin/jobs` + `admin/projects` + `admin/model` every N seconds (default 15,
  adjustable in the toolbar). It detects three transitions and beeps + logs +
  flashes the banner: service **down**, a job newly **failed**, a sync newly
  **errored**. Each tick is wrapped so one failed fetch never kills the refresh loop.
- **Tabs**:
  - **Dashboard** — service health + doctor + a **model & GPU card** (model
    download state as 未下载/下载不完整/下载中/已就绪, whether vectors can be
    generated, the inference device + GPU/CUDA-EP status) + buttons for
    login/logout/verify, deps install, model download / **redownload** / purge,
    doctor, cleanup, jobs purge.
  - **Projects** — lists **ALL online Jama projects** (click 「加载线上项目」),
    marking which are already cached locally. **Multi-select** (Ctrl/Shift) then
    batch Init/Rebuild/Update; single-project Init/Rebuild/Update/vectors-build/
    vectors-purge/status/purge per selected row.
  - **Sync** — per-project schedule edit + run-now + remove.
  - **Jobs** — queue + cancel + purge + detail.
  - **Tools** — cache verify/inspect, vectors/deps/model status.
  - **Query** — read-only search/semantic/items/SQL console.
- **Thread rule**: only the Tk main thread touches widgets; the monitor/launcher
  threads gather data then hop back via `root.after(0, cb)`.

### CLI ↔ GUI coverage (every admin command has an HTTP endpoint)

The GUI is a pure HTTP client (never imports `server.jama_client`, so Jama stays
read-only by construction). To let it cover the commands that were previously
CLI-only, the service gained these endpoints (all **local** writes — cache/vectors/
model/schedule files; **no new Jama call site, no Jama writes**):

| CLI command | HTTP endpoint |
|-------------|---------------|
| `admin doctor` | `GET /api/admin/doctor` (via shared `diagnostics.doctor_report`) |
| `admin auth-verify` | `POST /api/auth/verify` |
| `admin cache-verify` | `GET /api/admin/cache/verify?project=` |
| `admin cache-inspect` | `GET /api/admin/cache/inspect?project=` |
| `admin cache-cleanup` | `POST /api/admin/cache/cleanup` |
| `admin purge --all` | `DELETE /api/admin/cache?all=true` |
| `admin init`/`rebuild`/`update` (per project) | `POST /api/admin/projects/:p/{init,rebuild,update}` (async job) |
| `admin batch-build` (multi-project) | `POST /api/admin/projects/batch` `{projects,kind,no_vectors,prune}` (async jobs) |
| `admin vectors-status` | `GET /api/admin/vectors?project=` |
| `admin vectors-build` | `POST /api/admin/projects/:p/vectors/build` (async job) |
| `admin vectors-rebuild` | `POST /api/admin/projects/:p/vectors/rebuild` (async job) |
| `admin vectors-purge` | `DELETE /api/admin/projects/:p/vectors` |
| `admin deps-status` / `deps-install` | `GET /api/admin/deps` / `POST /api/admin/deps/install` |
| `admin model-status` | `GET /api/admin/model` — returns `state` (absent/incomplete/downloading/ready), `capability` (can-generate-vectors + device + GPU/CUDA-EP) |
| `admin model-download` / `model-redownload` / `model-purge` | `POST /api/admin/model/download` / `POST /api/admin/model/redownload` (purge+refetch) / `DELETE /api/admin/model` |
| `admin jobs-purge` | `DELETE /api/admin/jobs` |
| (GUI only) force-stop service | `POST /api/admin/shutdown` — service self-exits (`os._exit`), so the GUI can stop ANY service (own child or externally started) |

(Already-HTTP commands — login/logout/auth-status, projects, sync-*, health,
config, jobs list/show/cancel — are unchanged.)

**Model download state** (`GET /api/admin/model` → `state`): `absent` (never
downloaded), `incomplete` (dir present but the ONNX weight is missing or <100MB —
an interrupted fetch), `downloading` (a model-download/redownload job is running),
`ready` (weight present + deps importable). `capability` aggregates this with the
GPU diagnostic into a single `capable` flag + reasons, so the GUI can show at a
glance whether vectors can be generated and on which device (GPU auto-selected via
ONNX Runtime's `[CUDAExecutionProvider, CPUExecutionProvider]` priority list —
GPU first, silent CPU fallback if the CUDA EP fails to register; `JAMA_EMBED_DEVICE=cpu`
forces CPU).

## Tests

This repo does not ship a `tests/` suite; the modules import cleanly and the
`GET /api/health`, `GET /api/config`, and `GET /api/admin/sync`. Correctness
of a cache build is verifiable via `python -m server admin doctor` and
`python -m server admin cache-verify --project <id>` (structural integrity +
meta/schema/FTS/orphan checks).

## License

MIT.
