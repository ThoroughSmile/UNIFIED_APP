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

## NEW_1 native Q4 app integration — 28 December 2026

**Goal:** Run the matched NEW_1 CPU candidate through Workspace on the user's own machine, with the ordinary llama.cpp runtime preserved as the default and comparison path.

The existing app importer accepted only the daemon and server binaries and the native manager launched the daemon without native-Q4 activation arguments. A Q4-enabled package could therefore be rejected at import or, after a permissive import change, still run the llama.cpp path. Either outcome would make an in-app comparison invalid.

The integration now recognizes only the exact pinned NEW_1 manifest descriptor (Qwen35 CPU source revision, checkpoint revision and SHA-256, plus the matching pinned llama.cpp CPU revision), verifies and installs the package's Qwen35 CPU license, and downloads the separate calibrated Q4 checkpoint from its immutable Hugging Face revision on first native-engine load. The checkpoint files are verified against the repository SHA256SUMS manifest and the fixed model.q35h SHA-256 before use. The downloaded checkpoint is kept in Workspace's runtime cache, separate from the GGUF model library.

When this descriptor is present, Workspace starts NEW_1 with explicit --native-q4-model-dir, --native-q4-weights and four-thread arguments. It confirms the server health response reports new1-native-q4-cpu before reporting the engine ready. A failed download, checksum, tokenizer or engine startup is an error; it never silently retries through llama.cpp. Packages without the exact descriptor retain their original llama.cpp daemon launch behavior. The UI names the option NEW_1 native Q4 (CPU) and explains first-load weight download and local inference.

Validation added to backend/tests/test_native_inference_runtime.py covers descriptor recognition, license preservation, rejection of a mismatched descriptor, explicit native-Q4 launch arguments, and unchanged llama.cpp launch for legacy packages. These tests have not yet been executed in this environment. The Windows release package validator now accepts either the legacy two-executable bundle or this exact pinned native-Q4 manifest and verifies every packaged file, including the required Qwen35 CPU license. The release instructions now name the NEW_1 CPU selector and explain its one-time verified weights download.\n\nThe app's local matched A/B comparison remains the acceptance step and must measure all four short/long prefill/decode categories against the app's actual llama.cpp CPU provider. The hosted 125.68% result is a prior reference, not an assumed on-machine result.
