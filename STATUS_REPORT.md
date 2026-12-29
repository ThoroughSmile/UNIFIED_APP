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


## Custom inference package and Workspace Runtime API — 28 December 2026

**User-facing engine selection:** llama.cpp CPU remains the default. Settings → Advanced presents only two engine choices: keep using llama.cpp CPU, or choose a custom inference engine ZIP through the native file manager. Selecting a package verifies, installs, and selects it in one operation. Users do not enter server addresses, ports, authentication tokens, executable names, or command-line settings. Engine process management remains in the backend.

**Generic runtime interface:** custom packages may implement the engine-neutral `workspace_runtime_v1` protocol. Its discovery contract describes tasks, modalities, supported chat options, model-load options, and tool-calling support. Its inference endpoint accepts structured task input and parameters and streams protocol-neutral progress, reasoning, text, tool, usage, completion, and extensible provider events. OpenAI-compatible adapters remain available as optional bridges, including for the bundled llama.cpp CPU runtime; they are no longer required for custom engines.

**Package delivery:** the NEW_1 repository now builds and publishes a verified Windows x64 runtime ZIP through GitHub Actions. The package includes a Workspace runtime manifest, executable inventory, model-format/capability declarations, launch templates, and its pinned native-Q4 asset descriptor. The package build also validates the engine-neutral API and the model ID passed from Workspace.

Published package: [NEW_1 Workspace Runtime v0.1.0-preview.11](https://github.com/ThoroughSmile/NEW_1/releases/tag/new1-workspace-runtime-v0.1.0-preview.11). ZIP SHA-256: `38a27db6249ff8763315276ba981616bc3780416e02942a075b62e635c36a3fe`. Package workflow: [run 52400049002](https://github.com/ThoroughSmile/NEW_1/actions/runs/52400049002) completed successfully on 28 December 2026.

**Workspace implementation status:** backend package verification/installation, manifest-driven launch arguments, optional pinned-asset downloads, protocol adapter, capability negotiation, and UI file selection are implemented in source. Automated test coverage has been added for safe ZIP extraction, hash/platform/protocol validation, unfamiliar executable names, package launch placeholders, generic model inventory, capability discovery, structured inference, native streaming events, and tool-schema conversion. The complete Workspace CI run after these changes is still required. The installed public Workspace 1.0.0 release predates the simplified picker; a refreshed Workspace installer is required before this UI is available in that installed build.

**Known scope:** the current Workspace model library and import UI still manage GGUF files. Custom package manifests declare supported model formats, but broader non-GGUF model-library/import support is a separate extension. The new runtime API itself is task/input/parameter based and is not restricted to chat-completions semantics.


## Custom inference ZIP import follow-up — 28 December 2026

The reported NEW_1 and IK import failures exposed a gap between runtime API compatibility and package-format compatibility. Workspace has adapters for `workspace_runtime_v1` and `openai_compatible` packages (and the separate LM Studio native adapter), but the custom ZIP importer still requires a Workspace package manifest before either custom runtime protocol can be selected. This means protocol compatibility alone does not currently make an arbitrary third-party ZIP importable; that integration is tracked separately from runtime API support.

The ZIP importer also imposed fixed 1 GiB per-file and 4 GiB aggregate extraction/manifest limits. Those package-size ceilings are being replaced with a disk-space preflight and streaming extraction budget. Hash verification, declared-size checks, ZIP path validation, duplicate-path rejection, symlink rejection, and the file-count safeguard remain in place. Pinned external asset-download defaults remain independently bounded and are not used as limits on a user-selected engine ZIP.


## Consolidated inference-package compatibility — 28 December 2026

The fixed package-size ceilings have been removed. ZIP extraction now uses available disk space and streaming size accounting while retaining path, duplicate-entry, symlink, file-count, size-integrity and SHA-256 protections.

Workspace now auto-wraps a plain Windows or Linux llama.cpp / IK llama.cpp server ZIP when it contains exactly one recognised server executable and no Workspace manifest. It generates an internal `openai_compatible` manifest using documented server options for model path, loopback host, port, context, threads and model alias. The normal manifest verification and SHA-256 inventory checks still run after that descriptor is generated. Ambiguous archives with multiple server executables are rejected rather than guessed. GPU backend support is labelled from companion runtime-library names; the server's own default offload policy is not overridden.

The importer tests cover raw IK server archives, companion DLLs, OpenAI-compatible protocol selection, detected Vulkan runtime libraries and ambiguous executables. The Windows installer workflow additionally downloads the exact published NEW_1 v0.1.0-preview.11 runtime ZIP, verifies its pinned SHA-256, and imports it through the production Workspace package manager before building the installer.

IK server argument compatibility was checked against the IK llama.cpp parameter reference: `--model`, `--host`, `--port`, `--ctx-size`, `--threads` and `--alias` are documented server parameters. See [IK llama.cpp parameters](https://github.com/ikawrakow/ik_llama.cpp/blob/main/docs/parameters.md).

**Release gate:** do not ask the user to reinstall until Windows package-import acceptance, full backend tests, frontend build, and the consolidated Windows installer all succeed. The NEW_1 import acceptance validates package installation; its first model load still downloads the manifest-pinned native-Q4 model asset and must be exercised separately before declaring full inference operation complete.


**CI check correction:** The first Windows run of the real NEW_1 ZIP acceptance step stopped before invoking the importer because that standalone workflow step had not installed Workspace's Python dependencies (`httpx` was missing). The general Windows/Linux suites passed. The installer workflow now installs `backend/requirements.txt` before executing the real-archive import check. This was a CI harness setup failure, not a rejection by the package validator.
