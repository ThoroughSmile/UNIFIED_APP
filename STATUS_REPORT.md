# Windows 1.0.0 Release Status

**Snapshot:** 17 December 2026  
**Branch:** `main`  
**Latest functional code snapshot:** `f80f57bba6c0463f34f385439c25c59701381ab9`  
**Release state:** Pre-release stabilization; not signed off  
**Previous status report commit:** `9d7c88b2069c8bf2aa531a083111722bbf9c113f`

## Completed in this stabilization segment

| Area | Change |
|---|---|
| Chat layout | Fixed the workspace shell and sidebar to the viewport; the chat transcript scrolls independently. Other workspace pages retain their own main-pane scrolling. |
| MCP execution | Added 10-second SSE keep-alive comments while MCP calls are running, a 120-second bounded timeout for local `read` calls, and retained the 60-second timeout for other stdio tool calls. |
| Node MCP setup | Workspace now installs dependencies automatically before launching a Node MCP project when `node_modules` is absent. It uses `npm ci` with a lockfile or `npm install` without one, applies a five-minute timeout, and surfaces bounded npm diagnostics on failure. |
| Read performance | Updated Unified MCP to skip full line indexing for files larger than 32 MB and stream only the requested range. The same fix is on Unified MCP `main` and `feature/searxng-private-search`. |
| Scrollbars | Hid app scrollbars across browser engines while preserving wheel, touchpad, touch, and keyboard scrolling. |
| Memory files | Added a compatibility deletion path for older Unified MCP versions that do not export `deleteMemoryFile`. It reuses the store's filename/path/database guards, protects the three default profiles, and removes SQLite sidecar files safely. |
| Model management | Added persistent, per-model display names, scoped to the selected model folder. The actual GGUF path remains the stable ID and is still shown in Settings. |
| MCP permissions | Added an independent Off / Ask each time / Allow automatically selection for each discovered tool, with persisted settings and execution-time enforcement. Off tools are excluded from the model's tool catalog. |
| MCP settings lifecycle | Previously active local stdio sessions now reconnect after server-definition, approval-mode, or per-tool permission changes. Previously inactive servers remain inactive. |
| Chat retry and stream diagnostics | Added Retry for the latest interrupted assistant response, preserving the original prompt and preceding context. The client now detects missing stream-completion events; unexpected backend stream exceptions are returned to chat and logged. |
| Search behavior rollback | Removed the unverified time, file-count, and byte-budget search restrictions from Unified MCP. Restored `workspace.mjs`, its search tests, and README to their pre-limit behavior on `UNIFIED_MCP/main`. |
| Documentation | Updated the README for model labels and individual tool approvals. Added regression coverage for the new behavior and legacy memory-store compatibility. |

## Validation status

The changes above have been committed directly to `main`. The existing CI workflow runs Python tests, Linux and Windows runtime smoke tests, frontend builds, Tauri host checks, and Windows NSIS installer packaging.

**Current app fix validation:** On functional code snapshot `f80f57bba6c0463f34f385439c25c59701381ab9`, Windows and Ubuntu backend compilation, all backend tests, and frontend production builds have completed successfully in [Actions run #50168790049](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50168790049). The Windows Tauri development-host check is still running; Windows installer packaging, packaged-sidecar smoke testing, and artifact publication are not yet confirmed.

**Search rollback validation:** The restored Unified MCP search files passed the main-branch test workflow in [Actions run #50167697017](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50167697017). This confirms the restored baseline implementation and tests pass; it does not establish the root cause of the app's interrupted chat stream.

**Workspace CI evidence:** On code commit `f0b9c7fdd4d21531d567a47421ab6cc7944b7980`, both Windows and Ubuntu test jobs completed successfully. This includes backend tests for MCP SSE heartbeats and the 120-second local read timeout, backend compilation, the managed llama.cpp smoke test, and the frontend production build. The Windows Tauri development-host check also passed. A subsequent report-only commit triggered another full run; its Windows and Ubuntu checks also completed successfully in [Actions run #50129381353](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50129381353). The Windows NSIS installer build is still running in [Actions run #50128543391](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50128543391), with newer report-triggered packaging checks also in progress. The packaged installer sidecar smoke test, artifact upload, and final installer result are not yet confirmed.

**Automatic Node setup CI:** The new dependency-bootstrap code and focused tests are in [Actions run #50141309806](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50141309806). The Ubuntu backend suite completed successfully; the Windows backend compile and test steps also completed successfully, and its managed llama.cpp smoke test is running. The Windows installer job has reached the Tauri development-host check. Final installer packaging and artifact publication are not yet confirmed.

**Unified MCP CI evidence:** The large-file sequential-read fallback and its regression test passed the full four-job matrix (Node 22.16 and 24.21 on Windows and Ubuntu) on the main branch. The corresponding tests also passed on the active `feature/searxng-private-search` branch. Follow-up runs with diagnostic assertions passed on [main run #50129236717](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50129236717) and [feature branch run #50129260207](https://github.com/ThoroughSmile/UNIFIED_MCP/actions/runs/50129260207). README-only follow-up runs on both branches also completed successfully.

The new tests cover model-label persistence/reset and folder scoping, individual MCP approval states and config validation, chat-stream keep-alives during slow tool calls, the longer local read timeout, automatic Node dependency setup with and without lockfiles, skipping setup when `node_modules` exists, useful install failures, large-file streaming fallback, memory deletion against older Unified MCP stores, and continued management visibility for legacy-disabled tools.

## Remaining release blockers

1. **CI and packaging:** The latest main-branch Windows and Ubuntu checks must pass, including the Windows installer job. Inspect the produced installer artifact before declaring the package ready.
2. **Automatic Node setup live check:** Once the updated Workspace build is available, connect a clean extracted `UNIFIED_MCP` folder and confirm the first connection installs dependencies without manual npm commands, then starts and discovers tools.
2. **Live MCP read and SearXNG regression:** Update/restart the local `UNIFIED_MCP-feature-searxng-private-search` server so it loads the new 32 MB sequential-read fallback. Re-run the exact `read` tool scenario on the previously affected file. Also re-run `search` against the configured SearXNG instance; unit tests pass, but the live private endpoint has not yet been confirmed end to end.
3. **Memory deletion against the installed branch:** Test creating, selecting, deleting, and refreshing a custom memory file against the actual configured Unified MCP project, including the feature branch that lacked `deleteMemoryFile`. Confirm the default Save Files remain protected.
4. **Per-tool permissions:** Verify Off, Ask each time (approve and deny), and Allow automatically across app restart/reconnection and for both stdio and remote HTTP servers. Confirm an Off tool is not offered to the model and changing an approval takes effect on the next session.
5. **Windows UI verification:** Confirm the sidebar remains stationary while the chat transcript scrolls, verify scrollbars are invisible while all panes remain scrollable, and check long conversation histories and Settings/MCP/Memory page scrolling at normal and smaller window sizes.
6. **Model-label verification:** Rename a top-level and nested GGUF model, switch between models, restart Workspace, and clear a label. Confirm the underlying model file is never moved or renamed.
7. **Code signing:** The current README still identifies the Windows installer as unsigned. Signing and the associated certificate/release process remain outstanding; do not describe the installer as signed.

## Release decision

**Do not sign off Windows 1.0.0 yet.** The requested code changes are on `main`, but the latest CI/package result and the live regression checks above are still required. The Windows installer workflow is already defined; once those checks pass, the remaining work is final artifact review and signing.
