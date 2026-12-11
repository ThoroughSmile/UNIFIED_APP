# Local AI Workspace

A local-first AI workspace designed to grow beyond a model launcher. The first milestone is a clean chat interface that connects to an OpenAI-compatible local model server. LM Studio is the initial server, but the connection is intentionally replaceable.

## Current milestone

- Discover models exposed by the local model server.
- Select a model and chat with it.
- Stream responses as they are generated.
- Stop an active response and start a new conversation.
- Keep the model server connection on the local machine by default.

Conversations are currently kept in browser memory and are not saved after a page refresh. Projects, persistent conversations, memory, MCP tools, multi-model workflows, and performance analytics are planned for later milestones.

## Requirements

- Windows 10 or later
- Python 3.11 or newer
- Node.js 22.12 or newer
- LM Studio or another OpenAI-compatible model server

## Run it

1. Start the local server in LM Studio. The default address is http://127.0.0.1:1234.
2. Load a model in LM Studio.
3. Run setup.bat once to install the dependencies.
4. Run start.bat to launch the backend and frontend.
5. Open http://127.0.0.1:5173 in your browser.

Keep the two launched command windows open while using the application. Close them to stop it.

## Configuration

The backend defaults to http://127.0.0.1:1234. Optional environment variables:

- MODEL_SERVER_BASE_URL — base URL of the OpenAI-compatible server.
- MODEL_SERVER_API_KEY — optional API key for servers that require authentication.

## Project layout

- backend/ — Python API and model-server connection.
- frontend/ — React interface.
- setup.bat — first-time dependency installation.
- start.bat — starts both application parts.

## Development direction

The workspace, not the model runner, is the product. The application should eventually coordinate projects, context, memory, tools, permissions, multiple models, and performance information. The inference engine should remain replaceable.

This is an early development repository. No license has been selected.
