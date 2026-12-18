# AI Workspace — Current Status & Handoff

**Date:** 18 December 2026  
**Phase:** Checkpoint 6 — foundation stabilization and MCP interruption diagnosis  
**App main head:** `524013c0fbf863424a7285cab76c829b7611c298` (status-only follow-up)  
**Functional app code:** `19afc64d4b44e5eb35dd19d067b486e58d809769`  
**Workspace MCP main:** `a47f4ff37e0028fd4d23fd13371cec9e1bcff08f`  
**Memory MCP main:** `70a643bbc18fb6eb349cea77c32816cc2e3697d2`

## Repositories and boundaries

- **App:** [UNIFIED_APP](https://github.com/ThoroughSmile/UNIFIED_APP)
- **Memory MCP:** [MemoryMCP](https://github.com/ThoroughSmile/MemoryMCP)
- **Workspace MCP:** [WorkspaceMCP](https://github.com/ThoroughSmile/WorkspaceMCP)
- **Legacy combined reference:** [UNIFIED_MCP](https://github.com/ThoroughSmile/UNIFIED_MCP) — untouched.
- AdventureBot — untouched.

Memory and Workspace are separate ordinary stdio MCP servers. The app recognizes first-party integrations by package metadata and supplies app-owned data/settings paths. Third-party MCPs continue through the generic discovery, connection, approval, and execution path; no global tool cap or blanket restriction was added.

## Immediate objective — persistent Workspace MCP chat interruption

The reported UI message is not proof that the MCP process crashed. The frontend previously marked a running tool call as “Interrupted” whenever an exception occurred before the terminal SSE `done` event, including stream-processing failures. That catch path also did not cancel a still-open HTTP request, potentially leaving the backend/tool worker running after the UI had stopped consuming the response.

**App fix in `19afc64`:** the chat catch path now distinguishes a deliberate request abort from an unexpected stream failure. A non-terminal failure cancels the active fetch; running tool calls are reported as failed with the actual error instead of being labelled as if the response simply ended. Deliberate user cancellation remains “Interrupted.” This is a concrete lifecycle correction, but the exact trigger on the user's machine has not yet been identified.

The backend wraps the complete model → MCP → model stream in SSE heartbeats, surfaces unexpected backend exceptions, and requires the explicit terminal event. Windows process creation also suppresses unwanted console windows.

### Search behavior preserved

The unverified search change that introduced a 30-second cutoff, parallel scanning, and search-level cancellation was removed. `WorkspaceMCP/workspace.mjs` and its tests are restored to their pre-diagnosis baseline. The app CI fixture mirrors that exact source and tests. Do not reintroduce search behavior changes without reproducing and measuring a specific failure.

## Validation

**App cross-platform and installer run:** [Run 50214994202](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50214994202), functional code commit `19afc64`. The overall run succeeded.

Windows and Ubuntu test jobs passed. Each ran the Workspace MCP protocol/workspace tests and all 289 backend tests; the Windows suite had one platform-specific skip. Both passed the managed llama.cpp install/import/launch/chat/shutdown smoke test and production frontend build.

The end-to-end regression starts the actual Workspace MCP Node child under the app's process supervisor, invokes the production OpenAI-compatible adapter using a local deterministic SSE model endpoint, reconstructs a fragmented function call, executes a search over a 1,201-file fixture over stdio, returns the tool result to the second model request, and consumes the chat response over a real loopback TCP/SSE route through its terminal `done` event. This passed on Windows and Ubuntu using the restored search implementation.

The Windows Tauri installer build passed. The packaged backend sidecar was launched hidden, its health endpoint returned `ok`, and its authenticated graceful-shutdown request completed with the process exiting. The installer was uploaded and published.

**Latest Windows installer:** [Download Local-AI-Workspace-Setup.exe](https://github.com/ThoroughSmile/UNIFIED_APP/releases/download/windows-latest/Local-AI-Workspace-Setup.exe)  
Size: 20,433,563 bytes  
SHA-256: `4aeda55c3561a206cc8260a03bbf16c8f5ba8add82c8af9a2f7e67be4595f0a6`

**Important limit of the E2E regression:** the model endpoint is a deterministic test responder, not a real LLM. The E2E proves the application adapter, stream lifecycle, orchestration, stdio server, search, and response reinsertion work together for the tested request. It does not prove the user's actual model will choose the same tool call or that the user's installed setup is correct.

**Memory MCP:** [Run 50203500728](https://github.com/ThoroughSmile/MemoryMCP/actions/runs/50203500728) passed. The Memory server's stdio protocol test covers `recall` and `remember`.

**Workspace MCP standalone CI:** its own Actions workflow still fails before any runner steps initialize. This is a runner/workflow limitation, not a reported Node test failure. The exact current Workspace source and tests are executed as part of App CI on Windows and Ubuntu, and passed there.

## Remaining live verification

A literal 100% guarantee cannot be established remotely: the user's exact installed app, selected local Workspace MCP folder, real model, and original search request have not been run together. The app launches the locally imported MCP project folder; it does not bundle the Workspace MCP source. A stale local folder can therefore continue running older code even when the app installer is current.

The latest installer now contains the frontend stream fix. The remaining user-environment check is to update the already-imported Workspace MCP folder **in place** to the current [WorkspaceMCP main branch](https://github.com/ThoroughSmile/WorkspaceMCP), preserving its folder path, reconnect it in the app, and repeat the exact search that previously interrupted. No changes to the legacy `UNIFIED_MCP` repository or AdventureBot are required.
