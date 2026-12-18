# AI Workspace — Current Status & Handoff

**Date:** 18 December 2026  
**App main:** `d19146584b418547b99ab49b11992b0931b8b920`  
**Workspace MCP main:** `37bc3f04d1e178106202a1a1f694bd8aa6abaaf5`  
**Memory MCP main:** `70a643bbc18fb6eb349cea77c32816cc2e3697d2`

## Repositories and boundaries

- App: [UNIFIED_APP](https://github.com/ThoroughSmile/UNIFIED_APP)
- Memory MCP: [MemoryMCP](https://github.com/ThoroughSmile/MemoryMCP)
- Workspace MCP: [WorkspaceMCP](https://github.com/ThoroughSmile/WorkspaceMCP)
- Legacy [UNIFIED_MCP](https://github.com/ThoroughSmile/UNIFIED_MCP) and AdventureBot remain untouched.

Memory and Workspace are separate ordinary stdio MCP servers. The app recognizes first-party integrations through package metadata and supplies app-owned settings/data paths. Third-party MCPs remain on the generic discovery, approval, connection, and execution path.

## web_search failure — cause and fix

The reported `WorkspaceMCP-main / web_search — Failed [object Object]` exposed two defects:

1. The split Workspace MCP had dropped the explicit fetch/timeout catch from the previously working combined MCP `web-tools.mjs`. A non-standard rejection object could be coerced to the literal `[object Object]`. The split server now restores provider/timeout handling and safely normalizes arbitrary error objects. Timeout, provider block, HTTP error, empty result, and network failure each produce readable MCP error text.
2. The app orchestrator did not inspect the standard MCP `isError: true` result flag. It could treat a tool-reported error as a normal result. It now extracts text content from that result and raises a normal orchestration failure, which the chat stream displays as a failed tool call with the real reason. This applies to stdio and HTTP MCPs, including third-party servers.

Commits:
- Workspace MCP: [`37bc3f0`](https://github.com/ThoroughSmile/WorkspaceMCP/commit/37bc3f04d1e178106202a1a1f694bd8aa6abaaf5)
- App: [`d191465`](https://github.com/ThoroughSmile/UNIFIED_APP/commit/d19146584b418547b99ab49b11992b0931b8b920)

Workspace search implementation is unchanged; the prior 30-second cutoff/parallel-search experiment remains rolled back.

## Focused validation

**App CI:** [Run 50219019354](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50219019354)

Both Windows and Ubuntu jobs passed:
- Workspace MCP protocol/workspace/web_search tests, including successful result parsing, object-shaped fetch failure, and timeout reporting.
- All 290 backend tests, including the orchestrator regression verifying an MCP `isError: true` result becomes a readable tool failure.
- Managed llama.cpp install/import/launch/chat/shutdown smoke test.
- Production frontend build.

The web-search regression tests mock provider responses; they validate parsing and error propagation without relying on an external search provider being available during CI.

**Installer status:** The Windows installer/release job for run #50219019354 is still running its Tauri host check. The previously published installer predates these latest app changes and must not be treated as containing the `isError` handling fix. Update this report with the new installer URL/checksum after packaging and sidecar smoke tests finish.

## Next required local sync

The app launches the separately imported Workspace MCP folder; it does not bundle that project’s source. Update the existing `WorkspaceMCP-main` folder **in place** to the current [WorkspaceMCP main](https://github.com/ThoroughSmile/WorkspaceMCP), preserving its configured folder path, then reconnect it. Install the new app build once the current release job completes.

The exact original search should then be repeated. No changes to the legacy combined MCP or AdventureBot are needed.
