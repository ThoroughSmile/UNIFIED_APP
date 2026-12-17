# AI Workspace — Current Status & Handoff

**Date:** 17 December 2026  
**Phase:** Foundation implementation and stabilization (Checkpoint 6)  
**Functional code checkpoint:** `153790aed1efefbd5134aa89c17cb1af952ab22e`  
**UNIFIED_MCP/main:** `f6ceb049b9af89a31281aefad6ad23bc80242a8c`

## Project direction

AI Workspace remains the primary cross-platform application (Windows first). It owns chat, runtime coordination, memory, permissions and MCP management. UNIFIED_MCP remains an independent server; the Discord bot remains untouched.

## Completed changes

- **MCP stdio reader lifetime:** The app's `_StdoutReader` counted all stdout characters against an 8 MiB discovery limit for the entire lifetime of a persistent MCP process. After enough normal tool responses, its reader thread stopped even though the child process remained alive. Subsequent calls could no longer receive responses, while the process still appeared to be running. This is a concrete app-side defect that matches the reported “CMD stays open, search immediately interrupts” symptom.
- **Targeted fix:** The 8 MiB cumulative budget now applies only to initial protocol negotiation and `tools/list` discovery. It is disabled once discovery completes; subsequent normal `tools/call` responses do not consume it. The existing per-message and tool-result validation remains unchanged.
- **Connection health:** A retained connection is healthy only while both its child process and stdout response-reader thread are alive. A stopped reader can no longer leave the app showing a false “Connected” state; stale sessions are closed and reported as `response_reader_stopped`.
- **Regression coverage:** A persistent-connection test sends 18 real `tools/call` responses of 480 KiB each (more than 8 MiB cumulatively) and verifies the connection keeps responding. A second test verifies cleanup when the response reader stops while the child process is still running.
- **Chat scroll:** Returning to the Chat tab now restores the scroll position to the latest messages at the bottom.
- **SSE error handling:** The frontend continues reading explicit error responses through the terminal `done` event. Explicit failures are shown as failed; only streams that close without completion are marked interrupted. Unexpected MCP execution exceptions are logged with credential-redacted tracebacks.
- **Retry:** The existing Retry action resubmits the original prompt with the preceding conversation context and does not duplicate the user message.

## Validation

The latest code commit `153790aed1efefbd5134aa89c17cb1af952ab22e` passed:
- Windows and Ubuntu backend test suites, including both new MCP reader regressions.
- Windows and Ubuntu frontend production builds.
- Windows and Ubuntu managed llama.cpp smoke tests.

[Latest CI run #50185990522](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/50185990522) is still running its Windows installer job. The Tauri host check is in progress; installer build, packaged-backend smoke test and release publication are not yet confirmed.

## MCP server scope

No code, tools, search behavior, permissions, or features in `UNIFIED_MCP` were changed in this work. Its search implementation remains on the restored pre-restriction baseline. Rebuilding the Node MCP server was unnecessary because the confirmed defect is in Workspace's custom stdio response reader, not in `workspace.mjs` or the MCP tool implementation.

## Remaining live validation

The original user-reported search must still be tested in the updated installed application. CI reproduces and verifies the lifetime-counter defect and its fix, but it cannot prove the user's exact live setup is resolved. After the updated Windows installer is published, rerun the exact previously failing search and confirm that returning from MCP/Settings to Chat lands at the bottom of the conversation.

Do not reintroduce search limits, tool restrictions, protocol rewrites, or unrelated refactors. Keep the next development step confined to any remaining failure from that live check.
