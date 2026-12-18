# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Phase:** First-party MCP split implemented; app and installer validated  
**Current app branch head:** `0039b4c6599fc5f956209ea786b9df3301e5a1d3`  
**Functional app checkpoint:** `ad14b979a70b398fc3ede8a268a42101891c209d`

## Repositories

- **AI Workspace app:** [UNIFIED_APP](https://github.com/ThoroughSmile/UNIFIED_APP)
- **Memory MCP:** [NEW-TEST-1](https://github.com/ThoroughSmile/NEW-TEST-1)
- **Workspace MCP:** [NEW-TEST-2](https://github.com/ThoroughSmile/NEW-TEST-2)
- **Legacy combined reference:** [UNIFIED_MCP](https://github.com/ThoroughSmile/UNIFIED_MCP) — preserved and not modified.
- AdventureBot was not touched.

## Architecture

The app now owns the first-party MCP integration contract. Memory and Workspace are separate ordinary MCP stdio servers, each with its own tools and repository. The app recognizes these first-party integrations through explicit `aiWorkspace.integration` package metadata and supplies their shared app-data/settings paths when launching them.

Third-party MCPs remain on the generic discovery, permission, connection, and execution path. No app-wide tool caps or blanket restrictions were introduced.

### Memory MCP

Tools: `recall`, `remember`.

The Memory MCP and the app Memory screen use the same SQLite profile files. The existing categories, explicit/automatic save modes, and three default profiles (`Save File 1/2/3`) are retained. The app owns profile selection, creation, copying, deletion, and dashboard operations; the MCP handles model-facing recall and saves.

When the new Memory MCP is imported, the app checks any configured legacy combined MCP and safely copies its profile databases using SQLite's backup API. It preserves the selected profile, leaves the old source databases untouched, and does not overwrite a destination that already contains data. Migration failures are surfaced rather than silently discarding the old data.

### Workspace MCP

Tools: `read`, `search`, `edit`, `web_search`.

The Workspace server was rewritten around the app's settings contract. It retains compact default reads, indexed line-range reads with sequential fallback for very large files, focused query excerpts, repeated-call guards, bounded recursive search, binary/generated-folder exclusions, precise edit operations, and web search.

Safe Mode does not advertise `edit`; Operator Mode does. The app reconnects a live Workspace MCP after a mode change so its discovered tool list updates. Restricted mode checks canonical paths to prevent traversal and symlink escapes. Existing access mode, permission mode, workspace root, and read limits are migrated from a configured legacy combined MCP.

A final protocol audit caught and fixed a real server issue: Workspace's `tools/list` handler still referenced the pre-split static list instead of the new Safe/Operator-aware tool-list function. The actual stdio server is now covered by a protocol test, not only function-level tests.

## App integration

- Added and persisted explicit first-party integration roles during local-folder discovery.
- Injected app-owned storage/settings paths only into the two first-party MCP processes. Generic third-party MCP process environments are unchanged.
- Replaced the old package-specific Memory dashboard bridge with the app-owned Python SQLite store, preserving the existing Memory API/UI response shape.
- Removed the retired `backend/unified_mcp_tools.py` bridge from the app.
- Added one-time legacy Memory database and Workspace settings migration.
- Added tests for app Memory routes, old-profile import, active-profile preservation, Workspace settings migration, process environment isolation, and Workspace tool-list refresh.
- The app still starts local MCPs using ordinary stdio JSON-RPC. Both new projects have no third-party npm dependencies and are launched directly through Node so npm output cannot contaminate the protocol stream.

## Validation — passing

**AI Workspace app:** [Run 50202353700](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50202353700) passed on Windows and Ubuntu. This includes backend tests, frontend production builds, managed llama.cpp smoke tests, the Windows Tauri installer build, and the packaged-backend sidecar smoke test. The workflow also uploaded the installer and published the `windows-latest` release.

**Latest Windows installer:** [Download Local-AI-Workspace-Setup.exe](https://github.com/ThoroughSmile/UNIFIED_APP/releases/download/windows-latest/Local-AI-Workspace-Setup.exe)  
<text>SHA-256: `c6ec4a5113361d148e721e38945db47900d5b37fb90c01ac1e6e420e0e027892`</text>

The installer was built from the functional app checkpoint `ad14b979...`. The subsequent app commits only changed `STATUS_REPORT.md`; the installer therefore contains the current functional code.

**Memory and Workspace protocol matrix:** [Run 50203223265](https://github.com/ThoroughSmile/NEW-TEST-1/actions/runs/50203223265) passed on Windows and Ubuntu with Node 22.16 and 24.21. It ran the actual Memory and Workspace stdio server tests, including discovery fallback, initialize, tools/list, Safe/Operator tool visibility, and a Memory `remember`/`recall` round-trip. The temporary Workspace validation mirror was then removed.

**Memory repository after cleanup:** [Run 50203500728](https://github.com/ThoroughSmile/NEW-TEST-1/actions/runs/50203500728) passed on Windows and Ubuntu with Node 22.16 and 24.21 after the temporary Workspace mirror was deleted. The Memory repository is cleanly standalone again.

**Workspace repository CI limitation:** [NEW-TEST-2](https://github.com/ThoroughSmile/NEW-TEST-2) contains its own test suite and workflow, but its GitHub Actions jobs are currently failing before any runner steps initialize. The exact Workspace source and protocol tests passed in the cross-platform validation run above; that run is explicitly a validation mirror, not a claim that NEW-TEST-2's own runner succeeded.

## Remaining live check

The application and both servers are implemented and CI-validated, but they have not yet been tested together on the user's installed machine. The next practical step is to clone each MCP repository locally, then use **MCP Servers → Add local server folder** in AI Workspace to import each project folder. Confirm that Memory shows `recall`/`remember`, Workspace shows `read`/`search`/`web_search` in Safe Mode, and `edit` appears after switching to Operator Mode. Confirm any old profiles are visible before disabling or removing the legacy combined server.

Do not delete the legacy `UNIFIED_MCP` repository or alter AdventureBot. Keep remaining changes limited to a failure reproduced during the live import/use check.
