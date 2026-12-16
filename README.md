# AI Workspace

AI Workspace is a local-first desktop application for chatting with your own models and connecting MCP tools. The main areas are **Chat**, **MCP**, and **Settings**.

## Chat

Chat uses a model loaded from Settings. Conversations are stored locally and are restored when Workspace is reopened. Messages can be copied, and conversations can be searched, renamed, exported, and removed.

## Settings

Settings keeps setup and model management in one place.

### AI engine

Workspace automatically looks for an existing llama.cpp server executable in PATH and common installation locations. When it finds one, it uses that installation. If no compatible installation is found, **Set up engine** downloads and verifies the supported Windows x64 CPU build into Workspace's own data directory.

The engine starts when a model is loaded. It does not need to be started separately.

### Models

Models can be added in either of two ways:

- **Import from computer** copies a local GGUF file into Workspace's model storage. The original file is left untouched.
- **Download** accepts a direct public Hugging Face GGUF file link. Paste the link to the individual .gguf file, not the model's general landing page. Workspace downloads it into its model storage and checks the GGUF file header.

A model can be selected and loaded from Settings. Only one model is loaded at a time. Unload it before switching to another model. Models can be removed from Workspace when they are not loaded.

## MCP

Select **Add server** and choose the folder that contains a local MCP server. Workspace looks for a supported Python or Node.js project and prepares the launch details from the files in that folder. The folder name is used as the server name; users do not enter command lines, transport settings, or environment variables.

Python server folders should contain a recognizable entry file such as mcp_server.py, server.py, or main.py. A local .venv is used when present. Node.js server folders should contain a package.json with a start script or a recognizable entry point. Required language runtimes and project dependencies must be available on the computer.

After adding a server, Workspace starts it and discovers its tools. The user can allow or disable individual tools for chat. Removing a server removes its Workspace entry; it does not delete the selected project folder.

UNIFIED_MCP and UNIFIED_MCP_MANAGER remain separate projects. Workspace manages connections to MCP servers without absorbing either repository.

## Local runtime architecture

Workspace manages the local inference lifecycle:

1. It detects an existing llama-server executable or downloads the supported runtime if none is found.
2. It stores imported/downloaded GGUF models in its own per-user model directory.
3. When a model is loaded, it launches its own local inference process bound to loopback and verifies that the process is ready for that model.
4. Chat sends requests through the Workspace backend to that process.
5. Workspace tracks and shuts down only the inference process it owns.

LM Studio and an externally launched model server are not required.

## Local data

Workspace stores its database, model files, runtime, configuration, and logs in the per-user application data directory:

- Windows: %LOCALAPPDATA%\Local AI Workspace
- macOS: ~/Library/Application Support/Local AI Workspace
- Linux: $XDG_DATA_HOME/local-ai-workspace, or ~/.local/share/local-ai-workspace when XDG_DATA_HOME is unset or not absolute.

The current local runtime package supports Windows x64 CPU and Ubuntu/Linux x64 CPU. The current build is CPU-only; Vulkan/CUDA detection and GPU offload are not included. macOS runtime acquisition and macOS/Linux desktop packaging are not part of this milestone.

The Windows installer includes the Workspace desktop app and backend. It does not bundle llama.cpp or model weights. Workspace detects or obtains the runtime after installation, and the user imports or downloads models.

## Run from source on Windows

Requirements:

- Windows 10 or later.
- Python 3.11 or newer.
- Node.js 22.12 or newer.

1. Run setup.bat to install or update development dependencies.
2. Run start.bat.
3. Open http://127.0.0.1:5173 if it does not open automatically.
4. Open Settings to confirm engine detection, add a GGUF model, and load it.
5. Use Chat.

For the installed desktop app, use the native folder picker to add local MCP server projects.

## Development and verification

- backend/ — FastAPI service, llama.cpp runtime/model management, MCP folder discovery and process management, SQLite persistence, and tests.
- frontend/ — React/Vite interface and Tauri 2 desktop host.
- setup.bat — development dependency setup.
- start.bat — launches the backend and frontend for development.
- .github/workflows/ci.yml — Windows and Ubuntu backend/frontend validation, managed-runtime integration tests, and Windows installer/sidecar smoke tests.

Backend tests from the repository root:

    backend\.venv\Scripts\python.exe -m unittest discover -s backend/tests -v

Frontend production build from frontend/:

    npm install
    npm run build
