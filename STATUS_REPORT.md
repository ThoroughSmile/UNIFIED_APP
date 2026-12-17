# Windows 1.0.0 Release Status

**Snapshot:** 17 December 2026  
**Branch:** `main`  
**Latest code snapshot:** `f34164d1f2a662607a895d321a404768a032f07e`  
**Release state:** Pre-release stabilization; not signed off  
**Previous main commit before this report:** `3a32b7c2211783b740eaa2539222e2eb89bf764c`

## Completed in this stabilization segment

| Area | Change |
|---|---|
| Chat layout | Fixed the workspace shell and sidebar to the viewport; the chat transcript scrolls independently. Other workspace pages retain their own main-pane scrolling. |
| MCP execution | Increased the bounded stdio tool-call timeout to 60 seconds and extended the remote HTTP tool response timeout while retaining the overall request deadline. |
| Memory files | Added a compatibility deletion path for older Unified MCP versions that do not export `deleteMemoryFile`. It reuses the store's filename/path/database guards, protects the three default profiles, and removes SQLite sidecar files safely. |
| Model management | Added persistent, per-model display names, scoped to the selected model folder. The actual GGUF path remains the stable ID and is still shown in Settings. |
| MCP permissions | Added an independent Off / Ask each time / Allow automatically selection for each discovered tool, with persisted settings and execution-time enforcement. Off tools are excluded from the model's tool catalog. |
| Documentation | Updated the README for model labels and individual tool approvals. Added regression coverage for the new behavior and legacy memory-store compatibility. |

## Validation status

The changes above have been committed directly to `main`. The existing CI workflow runs Python tests, Linux and Windows runtime smoke tests, frontend builds, Tauri host checks, and Windows NSIS installer packaging.

**CI evidence:** On commit `ac29f586ceafb91434e245cf36056db9179056fb`, both Windows and Ubuntu test jobs completed successfully. Those jobs included backend compilation/tests, the managed llama.cpp smoke test, and frontend build. On an earlier commit containing the current frontend and model-alias implementation, the Windows Tauri development-host check also passed. The Windows NSIS installer build has been observed in progress but has not yet produced a verified artifact.

**Latest compatibility update:** The most recent legacy-disabled-tool inventory tests are queued in GitHub Actions run [#50109603431](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50109603431). Until that run completes, the final change set is not fully CI-verified.

The added tests cover model-label persistence/reset and folder scoping, individual MCP approval states and config validation, the longer stdio tool-call timeout, memory deletion against an older store without the newer deletion export, and continued management visibility of tools disabled by older configuration.

## Remaining release blockers

1. **CI and packaging:** The latest main-branch Windows and Ubuntu checks must pass, including the Windows installer job. Inspect the produced installer artifact before declaring the package ready.
2. **Live SearXNG regression:** Re-run the exact `UNIFIED_MCP-feature-searxng-private-search / search` scenario using the configured SearXNG instance. The timeout has been extended, but the real search workflow has not yet been confirmed end to end.
3. **Memory deletion against the installed branch:** Test creating, selecting, deleting, and refreshing a custom memory file against the actual configured Unified MCP project, including the feature branch that lacked `deleteMemoryFile`. Confirm the default Save Files remain protected.
4. **Per-tool permissions:** Verify Off, Ask each time (approve and deny), and Allow automatically across app restart/reconnection and for both stdio and remote HTTP servers. Confirm an Off tool is not offered to the model and changing an approval takes effect on the next session.
5. **Windows UI verification:** Confirm the sidebar remains stationary while the chat transcript scrolls, and check long conversation histories and Settings/MCP/Memory page scrolling at normal and smaller window sizes.
6. **Model-label verification:** Rename a top-level and nested GGUF model, switch between models, restart Workspace, and clear a label. Confirm the underlying model file is never moved or renamed.
7. **Code signing:** The current README still identifies the Windows installer as unsigned. Signing and the associated certificate/release process remain outstanding; do not describe the installer as signed.

## Release decision

**Do not sign off Windows 1.0.0 yet.** The requested code changes are on `main`, but the latest CI/package result and the live regression checks above are still required. The Windows installer workflow is already defined; once those checks pass, the remaining work is final artifact review and signing.
