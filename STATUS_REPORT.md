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

**Workspace implementation status:** backend package verification/installation, manifest-driven launch arguments, optional pinned-asset downloads, protocol adapter, capability negotiation, and UI file selection are implemented in source. Automated test coverage has been added for safe ZIP extraction, hash/platform/protocol validation, unfamiliar executable names, package launch placeholders, generic model inventory, capability discovery, structured inference, native streaming events, and tool-schema conversion. The complete Workspace CI suite has passed on Windows and Ubuntu. The installed public Workspace 1.0.0 release predates the simplified picker; a refreshed Workspace installer is required before this UI is available in that installed build.

**Known scope:** the current Workspace model library and import UI still manage GGUF files. Custom package manifests declare supported model formats, but broader non-GGUF model-library/import support is a separate extension. The new runtime API itself is task/input/parameter based and is not restricted to chat-completions semantics.


## On-machine NEW_1 versus bundled llama.cpp comparison — 29 December 2026

The app retains the bundled, CPU-only llama.cpp runtime as its default and keeps the custom runtime as a separate selectable provider. Both providers use the same Workspace GGUF model library. The current NEW_1 Windows runtime package is published as v0.1.0-preview.11 and declares its native Q4 checkpoint as a pinned, checksum-verified first-use asset.

The first-use asset is the native Qwen3.5 H128/Q4-G32-DOT4 checkpoint. NEW_1 reads GGUF model metadata and tokenizer information from the selected Qwen3.5 GGUF, validates exact token-ID mappings against the native checkpoint, and executes the native checkpoint weights. Therefore the on-machine comparison is a practical engine/package comparison using the same GGUF model entry, context, prompt, output limit, sampling settings and CPU thread count; it is not a pure kernel comparison of identical quantized weight files.

Workspace CI and the actual NEW_1 ZIP import check have passed. Package import alone did not prove model loading or inference through Workspace. The release gate is now an end-to-end Windows check using the production runtime managers and adapters: run bundled llama.cpp, run NEW_1 with its pinned asset, stream a response from both using the same Qwen3.5 GGUF and settings, unload each, and switch back to llama.cpp. The installer must not be published as comparison-ready until this check passes.

Comparison conditions for that acceptance check: one shared Qwen3.5 0.8B Q4_K_M GGUF; 8,192-token context; the same physical-core thread count (four on the target laptop); one concurrent request; identical prompt and sampling settings; 96-token output limit. The bundled llama.cpp acceptance run explicitly sets its reasoning budget to zero so the short smoke-test answer is not consumed by an extended reasoning phase. Record model load time, time to first token, prompt/completion usage and end-to-end generation rate for both. Hosted-runner timings are only a functional check and are not a prediction of laptop performance.

The current app's pinned llama.cpp baseline is the bundled upstream b13382 CPU release. On-machine results must compare NEW_1 against that actual app baseline, not against a separate benchmark-only build. First NEW_1 model load downloads its pinned native-Q4 asset once; subsequent loads use Workspace's verified local asset cache.


The first production-manager acceptance run (commit `b695fa6`) built and packaged Workspace successfully but failed during streaming because the validator received no final-text event. The installer upload/release was correctly blocked. The validator fix is committed on `main` as `e722a78`: it disables llama.cpp reasoning for the smoke-test baseline, raises the output limit from 24 to 96, accepts terminal-message output where supplied, and includes event/usage details in future failure messages. The corrected Windows acceptance run is pending; the comparison is not yet cleared for laptop testing.


## Local Windows source-build stability — 29 December 2026

A local Windows 10 source build reached the Tauri package build script, successfully ran the Windows resource compiler, then that generated Rust build helper exited with `0xC0000005` (`STATUS_ACCESS_VIOLATION`). This is a process crash, not a Rust compiler diagnostic; the short excerpt alone does not identify the exact faulty instruction.

The release launcher defined a `-Jobs` limit but did not pass it through to Cargo for the Tauri app build. Cargo therefore selected its own logical-CPU parallelism, which can differ substantially between a hosted Windows runner and a laptop. The launcher now caps Tauri/Cargo compilation at two jobs by default. When the transcript contains the specific access-violation code, it automatically cleans release artifacts and retries once with a single Cargo job. Other build errors still fail immediately and are not masked.

Windows CI validates the script PowerShell syntax and guards the new job-limit/retry behavior. The hosted Windows installer workflow still performs a fresh full build and the production-manager inference acceptance. A hosted build cannot reproduce every local Windows 10 environment; if the access violation persists after the serial retry, inspect the full `build-windows-release.log` and Windows Application Error event for the faulting module/offset before changing dependency versions.


## Custom inference ZIP import: real desktop API acceptance — 29 December 2026

The prior release gate imported NEW_1 by calling the production runtime manager directly. That validated ZIP extraction, manifest/hash checks and installation, but it did not exercise the API route invoked by the Tauri file-picker UI. The frontend operation consists of a POST to `/api/runtime/native/install`, a second POST selecting `native_inference`, and a status refresh.

The importer route now converts unexpected exceptions into an HTTP 500 JSON response and prints the full traceback to the backend log. This prevents an internal exception from being converted by the outer server-error middleware into a response without CORS headers, which Chromium can report only as `Failed to fetch`. Expected package validation errors remain HTTP 422.

The Windows end-to-end acceptance now installs the published NEW_1 ZIP through the actual FastAPI route, checks CORS preflight from the Tauri origin (`http://tauri.localhost`), selects NEW_1 through the provider API, and then proceeds with real model load/inference, unload and fallback. Backend unit tests separately cover the Tauri preflight and CORS-visible error response. The UI also names the import stage that failed, rather than treating picker, package-install, provider-selection and status-refresh failures as one undifferentiated operation.

This is the relevant acceptance gate for the reported `Failed to fetch` issue; direct runtime-manager tests alone are no longer sufficient.


## Raw llama.cpp / IK ZIP import regression — 29 December 2026

A later integration change removed `_synthesize_llama_server_manifest` and the raw-server ZIP tests but left the fallback call in `NativeInferenceRuntimeManager.install_package()`. Any selected ZIP without a root-level `workspace-runtime.json` therefore raised an `AttributeError` before package classification. The earlier NEW_1 acceptance did not catch this because that archive supplies its own Workspace manifest and bypasses the fallback.

The compatibility helper has been restored. It converts a plain llama.cpp or IK llama.cpp server ZIP containing exactly one recognised server executable into a verified internal `openai_compatible` manifest. Ambiguous server archives are rejected explicitly; archives without a supported manifest or recognised server executable are rejected as invalid packages rather than failing with an implementation exception. Regression tests cover plain llama.cpp, plain IK llama.cpp, ambiguous server executables, and unsupported ZIPs.

**Verification status:** source and regression tests are committed; Windows/Ubuntu backend CI and the refreshed Windows installer acceptance must pass before treating this correction as released.

## NEW_1 model compatibility preflight — 29 December 2026

A real Workspace model-load attempt reached the NEW_1 daemon, which rejected the selected GGUF because the native Q4 loader expects Qwen3.5 0.8B dimensions (embedding length 1024) while the selected model declared 2560. The engine's strict C++ profile checks were correct; the Workspace manifest advertised only the broad \`gguf\` file extension and did not declare the narrower model architecture supported by this optional native-Q4 route.

The correction adds an optional \`model_profile\` to Workspace runtime manifests. NEW_1 includes it only when the native-Q4 backend is built. Before downloading the pinned native checkpoint or starting the server, Workspace reads the GGUF v2/v3 metadata with bounded parsing and verifies the architecture, embedding length, decoder trunk block count (including optional NextN/MTP), and feed-forward width. Generic llama.cpp and third-party packages without a model profile retain their existing model-format behavior.

Regression coverage exercises a supported 0.8B GGUF metadata fixture, the reported 4B embedding-width mismatch, an unrelated architecture, malformed metadata, and the optional MTP-block case. The 4B rejection must occur before asset download or process creation.

The acceptance gate is advanced to NEW_1 \`0.1.0-preview.13\`. The existing Windows release test downloads the pinned real Qwen3.5 0.8B GGUF, imports NEW_1 through the actual Workspace HTTP route, loads and streams a response through NEW_1's native-Q4 path, unloads it, switches back to bundled llama.cpp, and verifies fallback recovery. This is a functional integration gate, not a performance benchmark.

**Verification status:** source changes and regression tests are prepared; do not treat preview.13 as install-ready until both backend test suites and the Windows real-model installer acceptance complete successfully. The previous preview.12 package must not be reused because Workspace keeps an installed version directory immutable when the same engine/version is imported again.

The model-selection flow now calls the side-effect-free `POST /api/models/validate` route before unloading a previously loaded model. The route uses the selected provider's real model-store resolution and compatibility rules; for NEW_1 it checks the declared GGUF profile without downloading the native checkpoint or starting a process. Thus an incompatible target is rejected before Workspace gives up the working model. The Windows real-model acceptance invokes this HTTP route with the pinned 0.8B GGUF before it starts generation. Both full backend CI matrices passed after correcting a test's expected diagnostic phrase; the end-to-end Windows release acceptance is still the remaining gate.

## NEW_1 dual-route GGUF compatibility and full-chain acceptance — 29 December 2026

The integration audit found a structural limitation beyond the original 4B dimension mismatch: NEW_1's daemon always sent selected GGUF files through its Qwen3.5 0.8B-specific graph, even though its package declared GGUF generically. Workspace can store several model files, but that does not make a fixed-architecture native graph a general GGUF engine.

The release architecture separates the two execution routes:
- Exact, acceptance-tested Qwen3.5 0.8B Q4_K_M bytes (full Qwen35 metadata contract plus pinned GGUF SHA-256) use NEW_1's specialized native Q4 backend and pinned H128/Q4-G32-DOT4 weights.
- Other valid GGUF models supported by the pinned upstream llama.cpp build use the package-contained `llama-server.exe` CPU route. They do not download or invoke the Qwen3.5-specific native weights.
- Workspace validates the selected model and chosen route before unloading any already-active model. The selected route is checked again at actual load time.
- The custom fallback advertises thinking-mode control only when the active bridge supports it, and forwards bounded `chat_template_kwargs` to the pinned upstream server.

NEW_1 preview.14 is being built. The Workspace installer release tag advances to preview.2 so the old installer asset is not overwritten. The acceptance gate uses real, SHA-256-pinned 0.8B and 4B GGUF files through the actual Workspace HTTP import, provider selection, preflight, model-load, chat-stream and unload endpoints. It then switches back to the bundled default llama.cpp route and verifies another complete chat. This tests integration and working generation, not performance parity.

**Verification status:** dual-route source changes and the strengthened release gate are staged for the next main commits. The current installer and NEW_1 preview.13 are not the dual-route build. Release remains blocked until NEW_1's Windows package workflow, Workspace CI on Windows and Ubuntu, and the new real-model end-to-end Windows acceptance all pass.



## Repository Code ZIP packaging correction — 29 December 2026

The intended user-facing downloads are the GitHub main-branch Code ZIPs from UNIFIED_APP and NEW_1, not a separately distributed Workspace installer or a separate NEW_1 runtime release ZIP.

The app repository previously ignored `frontend/src-tauri/resources/llama.cpp/`, so a fresh UNIFIED_APP Code ZIP omitted the pinned runtime used by the default CPU provider. This is being corrected by tracking the pinned Windows llama.cpp runtime in the repository, adding a SHA-256 inventory and executable-version check, and making setup/start validate the bundled payload.

The Windows acceptance workflow now downloads the actual UNIFIED_APP Code ZIP after the runtime is committed, validates its required files and runtime manifest, builds the app from that extracted archive, then runs the installed-desktop/live-sidecar real-model acceptance tests. The generated installer is only a temporary CI test vehicle; it is not the user-facing download. The workflow result remains the release gate for this repository archive.


## Portable application in repository Code ZIP — 30 December 2026

The intended user-facing Workspace download is the GitHub UNIFIED_APP/main Code ZIP, not the temporary installer created by CI. The final archive is to contain the runnable Windows x64 Tauri desktop under portable/, its compiled Workspace backend sidecar, the pinned llama.cpp CPU runtime and dependencies, the complete source tree, verification manifests, and RUN-WORKSPACE.bat at the repository root.

The Windows workflow stages the portable files from the tested fresh install, commits them to main, downloads the actual resulting Code ZIP, verifies every portable file against its SHA-256 manifest, launches the portable desktop from the extracted ZIP, imports NEW_1, and runs real-model load/chat/unload acceptance through the live sidecar. The temporary installer is only a CI assembly/test harness and is not the user download.


## Windows local build test isolation regression — 29 December 2026

A user's local release build stopped before frontend/Rust compilation because 6 of 351 backend tests inherited the user's real saved custom-provider selection from %LOCALAPPDATA%. The test module had isolated SQLite only; its globally constructed Workspace runtime managers still loaded the developer's live provider config. This caused llama.cpp-specific endpoint tests to run against the custom provider and fail with 409/provider mismatch assertions.

Fix on main:
- backend/tests/test_app.py points LOCALAPPDATA, XDG_DATA_HOME, and HOME at a per-run temporary app-data root before importing app.py, restores every environment value immediately after import, and asserts runtime managers remain inside that disposable root with the expected clean llama.cpp default.
- build-windows-release.ps1 runs the complete backend suite with a separate temporary LOCALAPPDATA and restores/deletes only that temporary test profile afterward. The user's existing Workspace profile is not modified.
- This is a test-harness isolation correction; it does not reset or change the user's selected inference provider in the actual installed app.

Release gate: do not call the build successful until the complete Windows release workflow has passed the backend suite, frontend production build, Rust/Tauri compilation, clean install, NEW_1 native and fallback real-model tests, live desktop-sidecar model tests, portable archive SHA-256 verification, and final repository ZIP extraction/launch tests.


## 30 December 2026 — Core runtime and chat delivery rewrite

**Directive:** preserve the existing Chat, conversation history, attachments, MCP tools and approvals, Memory, Settings, Model Lab, generic custom-engine importer, bundled llama.cpp runtime, and NEW_1 package protocol while replacing the unstable runtime/chat control paths.

**Core changes in this rewrite:**
- Add a single-flight runtime lifecycle coordinator. Duplicate model loads are rejected immediately; progress/lifecycle reads do not wait on an inference manager lock held by model startup; cancellation is routed to the selected provider.
- Move SSE framing, event decoding, reasoning-vs-visible answer tracking, replacement events, tool-approval pauses, and the visible-output deadline into a standalone frontend controller.
- Add deterministic frontend tests for fragmented UTF-8/SSE data, multiline frames, visible-vs-reasoning output, replacement events, and stalled streams.
- Keep the rendered Tauri WebView2 acceptance gate, including cold model asset download visibility, real answer DOM mutation, warm reload, and final Code ZIP launch.

**Known prior release failure:** the installed desktop/sidecar launched, but a previous rendered-chat test failed before accessing the WebView because Playwright was absent from the validator environment. Commit `7d48e2c` corrected that dependency setup; the later cold/warm UI test changes are retained.

**Acceptance required before asking the user to try anything:** full backend suite on Windows and Linux, frontend controller tests, production frontend build, installed Tauri WebView2 cold-load/download/answer test, warm reload test, and final repository Code ZIP integrity and launch checks. A backend API response alone is not UI acceptance.
