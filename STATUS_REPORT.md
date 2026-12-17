# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Phase:** Foundation implementation and stabilization (Checkpoint 6)  
**UNIFIED_APP/main:** `9ed241546a60a64801dacb78b6a68c8e9908c22e`  
**UNIFIED_MCP/main:** `f6ceb049b9af89a31281aefad6ad23bc80242a8c`

## Project direction

AI Workspace remains the primary cross-platform app (Windows first). It owns chat, runtime coordination, memory, permissions and MCP management. UNIFIED_MCP remains a separate server; the Discord bot remains untouched.

## Completed and verified

- **App CI and Windows package:** [Run #50170628178](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50170628178) passed Ubuntu and Windows backend tests, frontend builds, managed llama.cpp smoke tests, Windows installer build and packaged-backend smoke test. The [Windows prerelease](https://github.com/ThoroughSmile/UNIFIED_APP/releases/tag/windows-latest) was updated from this successful run. It is unsigned and is not a stable signed release.
- **MCP settings lifecycle:** previously connected local stdio servers are reconnected after approval/configuration changes; previously inactive servers remain inactive. Automated regression tests pass. Live confirmation remains outstanding.
- **Chat Retry and stream diagnostics:** Retry resubmits the original prompt with preceding context. The frontend checks for the terminal `done` event; unexpected backend stream exceptions are surfaced and logged. Automated build/tests pass; live behavior remains unverified.
- **UNIFIED_MCP search rollback:** the speculative search restrictions were removed. [Restored MCP CI #50167697017](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50167697017) passed. Do not alter search limits or behavior without evidence and authorization.

## Current MCP interruption investigation

The reported symptom is an immediate chat interruption while an MCP tool is shown as running. The MCP CMD window reportedly stays open. That does not establish whether the app-owned request completed: the app launches the stdio child with stdout/stderr piped, and stderr is retained in the app's internal diagnostics rather than necessarily appearing in the console.

Code inspection confirms:
- The UI synthesizes “Interrupted” when its chat stream ends while a tool call is still marked running. It is not an MCP server response.
- The backend emits `tool_started`, executes the MCP call on a worker thread, sends SSE keep-alive comments while waiting, then should emit `tool_succeeded` or `tool_failed`.
- The frontend consumes the stream until the backend's `done` event. The current code does not yet identify why the observed stream closes before the tool result.

**Root cause remains unresolved. No fix to the interruption is claimed.** Static review has not justified a further MCP or search change.

## Next action

Install/update to the [latest Windows prerelease](https://github.com/ThoroughSmile/UNIFIED_APP/releases/tag/windows-latest) built from the current main head, then run the exact search that previously interrupted. This ensures the new diagnostics are actually in the running app. If it still fails, preserve the exact chat error text and inspect the app backend's stream/cancellation logs. Continue tracing the app-to-MCP lifecycle only; do not modify UNIFIED_MCP search behavior.

## Remaining live checks

Verify the original MCP search, Retry, active/inactive reconnect behavior, live Off/Ask/Allow tool permissions, memory-file deletion, model-label persistence and Windows UI scrolling. Separate all live checks from CI/package validation; do not mark these complete until confirmed in the running app.
