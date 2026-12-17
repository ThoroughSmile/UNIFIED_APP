# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Current phase:** Foundation implementation and stabilization (Checkpoint 6)  
**UNIFIED_APP functional code:** `f80f57bba6c0463f34f385439c25c59701381ab9`  
**UNIFIED_APP status/report commit:** `95481730e0c1d4ca8c93e666425b96523e525bd9`  
**UNIFIED_MCP/main restored baseline:** `0b43e10cdfc4964b155545473b111a7a9e3f0d1c` content restored through three follow-up commits.

## Project direction

AI Workspace is the primary cross-platform application (Windows first; macOS, Linux, Android and iOS remain design targets). The app owns its UI, model/runtime coordination, chat, memory, permissions and MCP management. Inference runtimes remain abstracted. UNIFIED_MCP is an independent MCP server providing tools; it must not be merged into the app. The Discord bot remains a separate project and must not be modified; reuse is limited to inspected, clearly portable code.

## Completed and verified

- **Windows packaging:** [App CI run #50168790049](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50168790049) completed successfully. Windows and Ubuntu backend compilation, full backend test suites, and frontend production builds passed. Managed llama.cpp smoke tests passed on both platforms. The Windows Tauri host check, NSIS installer build, packaged-backend health/shutdown smoke test, artifact upload and prerelease publication all passed.
- **Installer:** [Windows prerelease](https://github.com/ThoroughSmile/UNIFIED_APP/releases/tag/windows-latest) contains `Local-AI-Workspace-Setup.exe`. The installer is not code-signed; do not describe it as a signed or final stable release.
- **MCP settings lifecycle:** Previously connected stdio servers are reconnected after configuration, approval-mode or tool-permission changes. Previously disconnected servers remain disconnected. Backend regression tests passed in the successful Windows/Ubuntu CI run.
- **Chat retry:** A Retry action is available for the latest interrupted assistant response and reuses its prompt and preceding conversation context without adding a duplicate user message. Frontend builds pass; live UI behavior has not yet been manually checked.
- **Chat stream diagnostics:** The client detects a stream that closes without the backend's completion event. Unexpected backend stream exceptions are returned to chat and logged. These changes improve diagnostics; they do not yet establish the root cause of the reported interruption.
- **UNIFIED_MCP search rollback:** The unverified search time/file/byte restrictions were removed. `workspace.mjs`, `tests/workspace-tools.test.mjs` and `README.md` were restored to their pre-restriction contents on `UNIFIED_MCP/main`. [Restored baseline CI run #50167697017](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50167697017) passed.

## Unresolved / not yet live-verified

1. **Chat/MCP interruption:** The reported failure was immediate; the MCP CMD window remained open and displayed no error. “Interrupted” is a frontend status when the chat stream ends while a tool call is still marked running; it is not proof that the MCP process crashed. Root cause remains unknown. Diagnose the app/SSE/request path using the new surfaced errors and logs before changing MCP tool behavior.
2. **Live reconnect check:** Verify that changing an allowed-tool setting preserves a previously active MCP connection, and that an intentionally disconnected server stays disconnected.
3. **Live retry and search checks:** Verify Retry in the running app and rerun the exact search that previously interrupted. CI passing does not replace these checks.
4. **Remaining release checks:** Live per-tool Off/Ask/Allow behavior, memory-file deletion against the configured MCP installation, model-label persistence, and Windows scrolling/UI behavior remain to be verified. Code signing is still outstanding.

## Immediate next action

Resume with the **same search that previously interrupted**, using the restored MCP search implementation and the updated app diagnostics. Determine whether the app receives a backend error, an incomplete SSE stream, or a normal tool result. Do not introduce search limits, timeouts, tool restrictions, new abstractions or unrelated refactors without evidence that they address the observed failure.

## Operating rule for the next session

Follow the restart prompt's evidence-first workflow. Preserve working behavior, work in small purpose-driven increments, minimize requests for user assistance, and update this report after each meaningful development block. Clearly separate automated CI, packaging verification and live user validation. Do not claim the reported interruption is fixed until the original scenario succeeds live.
