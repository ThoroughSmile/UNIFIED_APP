# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Phase:** Foundation implementation and stabilization (Checkpoint 6)  
**UNIFIED_APP/main:** `015c28e060f2fed318be5f7d1526cd86c70d71c0`  
**UNIFIED_MCP/main:** `f6ceb049b9af89a31281aefad6ad23bc80242a8c`

## Project direction

AI Workspace remains the primary cross-platform app (Windows first). It owns chat, runtime coordination, memory, permissions and MCP management. UNIFIED_MCP remains independent; the Discord bot remains untouched.

## Completed and verified

- **Windows package:** [App run #50170628178](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50170628178) passed Ubuntu and Windows backend tests, frontend builds, managed llama.cpp smoke tests, Windows installer build and packaged-backend smoke test. The [Windows prerelease](https://github.com/ThoroughSmile/UNIFIED_APP/releases/tag/windows-latest) was updated from that successful run. It is unsigned.
- **MCP settings lifecycle:** previously connected local stdio servers are reconnected after approval/configuration changes; previously inactive servers remain inactive. Automated regression tests passed.
- **Chat Retry:** retries the original prompt with preceding context. Live behavior remains unverified.
- **UNIFIED_MCP search rollback:** unsupported search restrictions remain removed. [Restored MCP CI #50167697017](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50167697017) passed. Do not change search behavior without evidence.

## Current interruption investigation

The reported failure is an immediate chat interruption while an MCP tool is shown as running; the MCP CMD window reportedly stays open. The CMD window is not conclusive: Workspace launches its own supervised MCP child with stdout/stderr piped into the app.

Code inspection established:
- The UI's “Interrupted” status is synthesized when the frontend stops receiving the stream while a tool is still marked running; it is not an MCP server response.
- The backend emits `tool_started`, executes the MCP call on a worker thread, sends SSE keep-alives while waiting, and then should emit a success or failure event.
- The frontend previously threw immediately upon an SSE `error` event, abandoning the following metrics and terminal `done` event. This could mislabel an explicit backend failure as an interruption.

## Latest targeted app changes

- `a013e71742dcecae9f5e4574f7a7a720b2fe4042`: unexpected generic MCP execution exceptions now write a credential-redacted traceback to the desktop host log instead of being silently replaced by a generic failure.
- `015c28e060f2fed318be5f7d1526cd86c70d71c0`: frontend now consumes the stream through its terminal event after an explicit error. A tool still running when the backend sends a completed error response is marked failed; it is marked interrupted only when the stream ends without completion.
- CI for these two commits is running: [backend/logging change](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50176188637), [frontend SSE change](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50176195341). Do not call them validated until those runs pass.
- **Root cause of the user's original failure is not yet confirmed, and no live fix is claimed.** No MCP server code or search behavior was changed.

## Next action

Check both CI runs. Once green, update/install the latest Windows prerelease and rerun the exact search that previously interrupted. If it still fails, inspect `%LOCALAPPDATA%\Local AI Workspace\logs\desktop-host.log` for the new `[MCP tool failure]` entry and correlate it with the chat error. Keep investigating the app-to-MCP request/stream lifecycle only.

## Remaining live checks

Verify the original search, Retry, active/inactive reconnect behavior, live Off/Ask/Allow permissions, memory-file deletion, model-label persistence and Windows UI scrolling. CI and packaging do not count as live validation.
