# AI Workspace

AI Workspace is a local-first Windows desktop application for chatting with local GGUF models and connecting MCP tools. Its main areas are **Chat**, **MCP**, and **Settings**.

**[Download the published AI Workspace 1.0.0 installer](https://github.com/ThoroughSmile/UNIFIED_APP/releases/download/v1.0.0/Local-AI-Workspace-Setup.exe)**

That published installer predates the current Manage Inference interface. To use the Custom Inference Engine integration, build the updated installer from the current `main` source using the Windows build launcher below. The installer is a normal Windows x64 setup executable. The published release is unsigned, so Windows may show a SmartScreen warning.

## Chat

The Chat model selector lists every model in Workspace storage. Selecting a model loads it and unloads the previously active model; the selector also provides an Unload action. Conversation history is stored locally and restored when Workspace is reopened.

Generation preferences are saved separately for each model. They include maximum response tokens, thinking mode, temperature, top-p, top-k, min-p, and repeat penalty. Context length and reasoning-token budget are load-time settings and require reloading the model to change.

## Settings

Settings keeps engine setup and model management in one place.

### AI engine

The Windows installer includes the pinned official llama.cpp CPU runtime. Workspace uses this bundled copy by default, so a separate LM Studio or llama.cpp installation is not required. Source/development builds without the bundled resource can still use **Set up engine** to download and verify the same supported runtime.

The engine starts automatically when a model is loaded.

### Models

Models are currently added by **Import from computer**, which copies a local GGUF file into Workspace model storage. Model search/catalogue and online downloads are not currently included.

Only one model can be loaded at a time. The Chat selector can switch between saved models and unload the active model. Settings lets users assign friendly display names to models; the original folder path remains the stable model identity and is shown below the selected label. Clearing a display name restores the original path. Models can be removed from Settings when they are not loaded.

## MCP

Select **Add server** and choose the folder containing a local MCP server project. Workspace looks for common Python and Node.js project layouts and prepares launch details automatically. The folder name is used as the server name; users do not enter command lines, transport settings, or environment variables.

Python server folders should contain a recognizable entry file such as `mcp_server.py`, `server.py`, or `main.py`. A local `.venv` is used when present, and Python project dependencies must already be installed. Node.js server folders should contain a `package.json` with a start script or a recognizable entry point. On the first connection, Workspace automatically installs Node.js dependencies when the project has no `node_modules` folder: it uses `npm ci` when a `package-lock.json` or `npm-shrinkwrap.json` is present, and `npm install` otherwise. Node.js and npm must be available on PATH. This setup step can download packages and run the project's normal npm lifecycle scripts; it is limited to five minutes, and installation errors are reported instead of silently failing.

The native folder picker is available in the installed desktop app and in the Tauri desktop development build. A browser-only Vite preview cannot access native folder selection.

After adding a server, Workspace can start it and discover its tools. Each discovered tool has an independent approval selector: Off, Ask each time, or Allow automatically. Off tools are withheld from the model catalog and denied at execution time; Ask tools request confirmation for every invocation. Changing a tool's approval disconnects the current local session so later calls use the updated policy. Removing a server removes its Workspace entry; it does not delete the selected project folder.

`UNIFIED_MCP` and `UNIFIED_MCP_MANAGER` remain separate projects.

## Local runtime architecture

Workspace manages the local inference lifecycle:

1. The Windows installer ships with a pinned llama.cpp CPU runtime; the app selects that copy before considering any system-installed executable.
2. It stores imported GGUF models in its own per-user model directory.
3. When a model is loaded, it launches its own local inference process bound to loopback and verifies that the process is ready for that model.
4. Chat sends requests through the Workspace backend to that process.
5. Workspace tracks and shuts down only the inference process it owns.

The bundled runtime is CPU-only. Vulkan/CUDA detection and GPU offload are not part of the default llama.cpp provider; GPU detection and offload belong only to the separate Custom Inference Engine. Model weights are not bundled and users import their own GGUF files.

The experimental Custom Inference Engine provider defaults to a 4,096-token context and currently allows up to 32,768. Qwen3.5 GGUF metadata advertises 262,144 tokens, but the custom CPU engine caps the first release lower because its float32 full-attention cache grows with the selected context length. This is a runtime memory policy, not the model's metadata limit.

## Run from source on Windows

Requirements:

- Windows 10 or later.
- Python 3.11 or newer.
- Node.js 22.16 or newer.
- Rust 1.94 or newer with the `x86_64-pc-windows-msvc` host toolchain (install through [rustup](https://rustup.rs)).
- Visual Studio 2022 or newer Build Tools with the **Desktop development with C++** workload.
- CMake 3.24 or newer is only needed for the optional Custom Inference Engine build (`-IncludeCustomEngine`).

1. Run `setup.bat` to install or update Python, the desktop sidecar builder, and frontend dependencies.
2. Ensure Rust 1.94+ is installed and available on PATH.
3. Run `start.bat`.
4. Setup builds the local backend sidecar once. Subsequent runs of `start.bat` open the Tauri desktop window directly. Re-run `setup.bat` after updating the source or its dependencies so the sidecar is rebuilt. The Tauri host starts the backend automatically; do not start a second backend separately.

## Build the Windows installer

Run `setup.bat` first if the Python, Node.js, or Rust project dependencies are not set up. Then double-click `build-windows-release.bat` from the repository root.

**Default behavior:** builds the Local AI Workspace installer using llama.cpp. It does not require the separate NEW_1 repository, does not build the experimental Custom Inference Engine, and does not ask you to choose a Qwen3.5 test model.

The build downloads the pinned llama.cpp CPU release, verifies its file size and SHA-256 digest, stages it as a Tauri resource, runs the complete Workspace backend test suite, and creates the Windows installer in `release-output\Local-AI-Workspace-Setup.exe`. The resulting installer contains llama.cpp; model weights remain separate and are imported by the user.

The Custom Inference Engine is optional. Only run `build-windows-release.bat -IncludeCustomEngine` when deliberately building that separate experimental runtime and when its full source folder and Qwen3.5 0.8B GGUF are available.

If any step fails, diagnostics are saved to `build-windows-release.log` beside the build script.

## Local data

Workspace stores its database, model files, runtime, configuration, and logs in the per-user application data directory:

- Windows: `%LOCALAPPDATA%\Local AI Workspace`
- macOS: `~/Library/Application Support/Local AI Workspace`
- Linux: `$XDG_DATA_HOME/local-ai-workspace`, or `~/.local/share/local-ai-workspace` when XDG_DATA_HOME is unset or not absolute.

The current milestone packages the Windows x64 desktop application. macOS/Linux desktop installers, mobile hosts, and signed update distribution are outside this milestone.

## Development and verification

- `backend/` — FastAPI service, llama.cpp runtime/model management, MCP directory discovery and process management, SQLite persistence, and tests.
- `frontend/` — React/Vite interface and Tauri 2 desktop host.
- `setup.bat` — Python, PyInstaller sidecar-build, and frontend dependency setup.
- `start.bat` — builds the Python backend sidecar, then starts the Tauri desktop development host (which starts Vite and the backend).
- `build-windows-release.bat` — builds and tests both the inference runtime and the updated Windows Workspace installer locally.

Backend tests from the repository root:

    backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v

Frontend production build from `frontend/`:

    npm install
    npm run build

Build the Windows installer from `frontend/`:

    npm run desktop:build


## Built-in MCP integrations

The application’s first-party tools are split into two independent local MCP servers. Add the Memory MCP and Workspace MCP project folders through **MCP Servers → Add local server folder**. Their `package.json` metadata lets the app identify each integration and provide the shared data directory/settings contract.

- **Memory MCP** — `recall` and `remember`; profile files and active-profile selection are shared with the app’s Memory screen.
- **Workspace MCP** — `read`, `search`, `edit`, and `web_search`; its settings are managed by the app’s Workspace controls.

Both use ordinary MCP stdio, so they can also be connected to other MCP-compatible clients. Third-party MCPs continue to use the standard generic integration path.
