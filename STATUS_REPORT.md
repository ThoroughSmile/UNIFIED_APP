# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Phase:** First-party Memory and Workspace MCP split; app integration and validation  
**App code checkpoint:** `ad14b979a70b398fc3ede8a268a42101891c209d`  
**Memory MCP:** [NEW-TEST-1](https://github.com/ThoroughSmile/NEW-TEST-1)  
**Workspace MCP:** [NEW-TEST-2](https://github.com/ThoroughSmile/NEW-TEST-2)  
**Legacy combined MCP:** [UNIFIED_MCP](https://github.com/ThoroughSmile/UNIFIED_MCP) remains preserved as the old reference/rollback project.

## Architecture decision

The app is now the owner of the first-party integration contract. The two local MCPs are separate, ordinary stdio MCP servers, each responsible only for its own tool domain. The app still supports generic third-party MCPs through the existing discovery, approval, connection and execution pipeline.

The application identifies its own integrations through explicit `aiWorkspace.integration` package metadata, not by assuming every local MCP is the old combined project. First-party processes receive only the app-owned storage/settings environment they require. Third-party MCP environments and tool handling remain on the generic path.

## New MCP responsibilities

**Memory MCP** — `recall` and `remember`. It uses the existing categories, explicit/automatic capture modes, and three default profiles (`Save File 1/2/3`). Its Node SQLite store and the app's Memory screen share the same SQLite files. The app owns profile creation, selection, copy, delete and dashboard operations; model-facing recall/save calls go through the Memory MCP.

**Workspace MCP** — `read`, `search`, `edit`, and `web_search`. The tool names and core call shapes remain familiar. The rewrite retains compact 100-line/8,000-character default reads, indexed line-range reads with a sequential fallback for very large files, query-focused excerpts, repeated-call guards, bounded recursive search, generated/binary-folder exclusions, and bounded results. Safe Mode omits `edit` from the advertised tool list; Operator Mode exposes it. Edit operations invalidate cached file indexes. Workspace settings are re-read for each operation.

Both servers use standard MCP JSON-RPC over stdio, log diagnostics to stderr rather than stdout, and have no third-party npm dependencies. They target Node 22.16 or newer.

## App integration completed in code

- Added an explicit integration role to MCP configuration and local-folder discovery.
- Injected the shared app data directory into first-party MCP processes only. Memory receives its memory path; Workspace receives its own settings-file path and initial workspace root.
- Replaced the old package-specific Memory dashboard bridge with an app-owned Python SQLite service. The API routes and existing Memory UI response shapes remain in place.
- Removed the retired `backend/unified_mcp_tools.py` bridge. The old combined MCP repository itself was not modified.
- Workspace controls now write the settings file consumed by the new Workspace MCP. Changing Safe/Operator mode reconnects an active server so the advertised `edit` tool list updates.
- Preserved one-time Workspace settings migration from an existing configured combined MCP.
- Added one-time Memory database migration from an existing configured combined MCP. It uses SQLite's backup API to copy profile data and active-profile selection into the app-owned store without changing the original files. It does not overwrite a destination that already contains profiles; an import warning is surfaced if migration fails.
- Generic third-party MCPs remain on the ordinary protocol/permission path; no app-wide tool caps or new restrictions were added.

## Validation

**Memory MCP:** [CI run 50202164234](https://github.com/ThoroughSmile/NEW-TEST-1/actions/runs/50202164234) passed on Windows and Ubuntu with Node 22.16 and 24.21. This includes profile operations, persistence, and legacy active-profile migration.

**Workspace MCP:** [Cross-platform validation run 50201908807](https://github.com/ThoroughSmile/NEW-TEST-1/actions/runs/50201908807) passed on Windows and Ubuntu with Node 22.16 and 24.21 using the exact Workspace source, core and tests. The temporary validation mirror has since been removed from the Memory repository. The Workspace repository's own Actions runner could not start its jobs under its current private-repository runner permissions, so the passing mirror matrix is the available validation evidence; it is not being presented as a successful run inside the Workspace repository itself.

**App backend and frontend:** [Run 50202426002](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50202426002), built from the report commit (the same functional code as app checkpoint `ad14b979a70b398fc3ede8a268a42101891c209d`), completed both Windows and Ubuntu app test/build jobs successfully. This includes the latest import-time Memory migration test, frontend production build and managed llama.cpp runtime smoke test.

**Windows installer:** The installer job in run 50202426002 is still at **Check Tauri development host**. Installer build, packaged-backend smoke test, and release publication have not been confirmed. The release asset currently visible on the `windows-latest` tag was not produced by a completed job in this run, so it must not be treated as the new installer.

## Remaining verification

1. Confirm run 50202353700 completes, including Windows backend tests, frontend build, Tauri host check, installer build and packaged-backend smoke test.
2. Install/import both new MCP folders in the built app. Confirm the tool lists show Memory and Workspace separately, test `read`/search and `recall`/remember, toggle Safe/Operator and verify `edit` appears/disappears.
3. Confirm any existing legacy profiles/settings are migrated and visible before removing or disabling the old combined server.
4. Repeat the exact user-reported read/search request in the installed app. CI validates the app's stdio reader fix separately; live behavior still needs confirmation in the user's installation.

Do not delete the legacy `UNIFIED_MCP` repository or alter AdventureBot. Do not restore the old single-server app coupling. Keep any remaining fixes tied to a reproduced app/MCP failure.
