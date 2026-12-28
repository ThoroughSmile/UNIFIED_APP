# AI Workspace — Future Updates Roadmap

**Updated:** 18 December 2026  
**Purpose:** A lightweight planning log for app improvements. This is not implementation authorization; agree on scope before starting each item.

## Current baseline

The app is considered generally functional. The MCP approval path works, the independent reference MCP completed an echo call, and WorkspaceMCP completed a real file read through the app.

Recent app cleanup has been committed to `main`:
- Moved chat model selection and load controls to the bottom of the chat window.
- Added a small context-usage ring beside the chat model selector. Hovering shows the latest measured context occupancy against that model's configured context length.
- Moved Context length into the rest of the per-model settings.
- Removed the in-chat shortcut hint, Copy draft button, and duplicate New conversation button in the model controls. The sidebar's New conversation control remains.
- Updated MCP folder-picker wording.
- Corrected Tauri confirmation handling so Remove/Delete actions wait for the user's actual confirmation choice.
- Clarified that performance Input/Output figures are totals across model calls. The separate context indicator uses the final model request's prompt plus generated tokens.

The context ring is based on the latest completed model request. A chat with no completed request yet has no measured value to show. Older saved messages created before this change will not have that measurement until the chat receives a new response.

## Planned follow-up

### 1. Verify the context-usage indicator

**Priority:** Next app check  
**Status:** Implemented in source; awaiting visual verification in the user's installed build

Confirm that the small circle beside the chat model selector is visible and that hovering displays a useful value such as `3,695 / 10,240 tokens · 36% used`.

The value represents the most recent model request's context occupancy, including prompt and generated tokens. It is distinct from Performance → Input total, which adds prompt-token usage across all model calls during a turn (including additional requests made around MCP tool calls).

No automatic summarization, message trimming, or context rollover is included in this update.

### 2. Verify fresh-conversation isolation and tool availability

**Priority:** Later app investigation  
**Status:** Unresolved observation; not a confirmed cross-chat memory issue

A greeting test produced reasoning that mentioned tool usage even though Memory MCP was disabled. This alone does not prove the model saw another conversation: the backend can provide tool definitions and tool-use guidance whenever other connected MCP servers expose tools, and models can also have learned tool-use patterns.

When revisiting this:
- Confirm exactly which messages and instructions are sent when a new conversation starts.
- Compare a new chat with other MCP servers connected against a new chat with all MCP servers disconnected.
- Verify that saved conversations are not automatically injected into a new chat.
- Consider making available tools more visible in the chat UI.

## Deferred

**Automatic conversation summaries and context rollover:** shelved for now. The current approach is to keep the user's manual per-chat context setting and provide a visible context-usage indicator. Reconsider automatic summaries only if long conversations become a practical problem.

## Working rules

- Keep changes small and specific. Avoid broad refactors while the app is in a good working state.
- Do not change app behavior beyond the agreed item.
- Do not modify WorkspaceMCP or Unified MCP while completing app-only cleanup.
- Preserve complete saved conversation histories.
- Validate actual user-facing behavior; mocked tests are supplemental, not proof of end-to-end functionality.
- Update this file as a concise planning log rather than recreating large handoff/reset prompts.


## Custom inference server support — 28 December 2026

**Authorization correction:** The earlier NEW_1-specific application changes were not authorized. They were reverted on `main` by commit `09c1d046afbe2ec7dd96c8bde648e947f3c75402`. The resulting tree matches the pre-integration application tree; the earlier commits remain in history but their application changes are no longer present at the branch head.

**New direction:** Custom Engine must be a generic connection point, not a list of engines that require app-specific importers or manifests. The implementation now introduces a local external-runtime profile based on the existing OpenAI-compatible adapter. It can connect to any engine that is already running locally and exposes:

- `GET /v1/models`
- `POST /v1/chat/completions` with streaming support

Workspace validates the endpoint before saving or selecting it, accepts an optional bearer token, stores it in its local runtime configuration without returning it to the UI, and limits the endpoint to loopback addresses. It does not launch, stop, install, or reconfigure the external engine. A proprietary engine protocol needs an OpenAI-compatible bridge; there is no single protocol shared by every inference engine.

**Comparison path:** llama.cpp CPU remains the default and unchanged reference path. The user can switch between llama.cpp CPU and the external server, use the same model checkpoint and prompts, and inspect each run's prompt and generation rates in Performance details or Model Lab. Generic servers frequently omit native timing fields. When usage tokens and first-token timing are available, Workspace derives output throughput and marks its TTFT-derived prompt figure as an estimate rather than reporting it as native prefill timing. If token usage is not reported, exact tokens-per-second cannot be calculated.

**Validation:** Focused tests cover local endpoint validation, profile persistence/clearing, bearer-token non-disclosure, and external-provider selection/recovery. GitHub Actions run [52396760596](https://github.com/ThoroughSmile/UNIFIED_APP/actions/runs/52396760596) completed successfully on 28 December 2026: the full backend suite passed on Windows and Ubuntu, the frontend production build passed, and Windows release-script syntax validation passed. The application has not yet been built and installed on the user's machine, and the local A/B performance run remains pending.
