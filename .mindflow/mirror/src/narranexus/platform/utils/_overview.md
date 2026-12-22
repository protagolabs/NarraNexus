---
code_dir: src/narranexus/platform/utils/
last_verified: 2026-12-02
stub: false
---

# utils/

Infrastructure utilities shared across `narranexus.platform` — database access, configuration, retry, timezone handling, and more.

## Directory role

`utils/` is the project's lowest-level shared library. It has no knowledge of Narratives, Modules, or Agent pipelines. Every other directory in `src/narranexus/platform/` is a consumer of `utils/`, never the other way around. The most critical cluster is the database stack, grouped under `utils/db/` since 2026-07-24: `db/schema_registry.py` defines table shapes, `db/db_backend.py` defines the driver interface, `db/db_backend_sqlite.py` / `db/db_backend_mysql.py` / `db/db_backend_sqlite_proxy.py` are the three concrete drivers, `db/database.py` provides the application-facing client plus the MySQL-to-SQLite dialect translator, `db/db_factory.py` manages the process-wide singleton, `db/dataloader.py` batches N+1 reads, and `db/sqlite_proxy_server.py` is the desktop proxy process (run.sh / Makefile / Tauri sidecar entrypoint `narranexus.platform.utils.db.sqlite_proxy_server`).

## Key file index

A curated index of the main entries, not a full listing of the directory. Each row below was checked against the source directory on 2026-12-02.

| File | Role |
|---|---|
| `db/` | The whole database stack (see the db/ mirrors): client, dialect backends ×3, factory, schema registry, dataloader, sqlite proxy server, dialect error/time helpers, plugin settings store |
| `settings.py` | (in parent dir) `Settings` singleton via `pydantic-settings` |
| `logging/` | Process logging package (replaced the old `service_logger.py`); `setup_logging()` is called once at startup by the process entrypoints, e.g. `backend/main.py`, `module_runner.py`, `services/module_poller.py` |
| `mcp_executor.py` | Transport-agnostic MCP tool invocation utility |
| `cost_tracker.py` | Ambient `ContextVar` for recording LLM API costs per agent turn |
| `retry.py` | `@with_retry` decorator with exponential backoff |
| `timezone.py` | UTC storage / user-timezone display / LLM-friendly formatting |
| `text.py` | Keyword extraction and smart truncation for mixed Chinese-English text |
| `exceptions.py` | `AgentContextError` hierarchy — typed errors with rich context |
| `fs/` | Filesystem-safety group: `confined_io.py` (fd-relative O_NOFOLLOW file ops — path check and open as one operation), `workspace_paths.py` (workspace/team/bus path layout + id-segment guard), `file_safety.py` (filename / zip-member / upload-size validation), `fs_safety.py` (make `~/.narranexus` dirs usable) |

## Collaboration with external directories

- **`repository/`** — all Repository classes receive an `AsyncDatabaseClient` obtained from `get_db_client()` and call its CRUD methods.
- **`agent_runtime/`** — enters `cost_context_scope(agent_id, db)` for the turn (set, then restore the previous pair on exit); uses `get_db_client()` to persist events and narrative updates.
- **`module_system/` and plugin modules** — module implementations call `get_db_client()` inside MCP tool handlers; `module_runner.py` / `run_channel_triggers.py` / `run_worker_supervisor.py` call `logging.setup_logging()`.
- **`backend/routes/`** — FastAPI routes import `get_db_client()`, `AsyncDatabaseClient`, timezone formatters, and `file_safety` validators.
- **`narrative/`** — the narrative and event CRUD layers (`_narrative_impl/crud.py`, `_event_impl/crud.py`) hold an `AsyncDatabaseClient`; `default_narratives.py` uses `timezone.utc_now()`.
