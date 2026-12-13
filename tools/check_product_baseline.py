from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")
BACKEND = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
MAIN = (ROOT / "frontend" / "src" / "main.jsx").read_text(encoding="utf-8")
RUNTIME_NORMALIZER = (ROOT / "frontend" / "src" / "runtimeSnapshot.js").read_text(encoding="utf-8")
START = (ROOT / "start.bat").read_text(encoding="utf-8")
SETUP = (ROOT / "setup.bat").read_text(encoding="utf-8")


def require(condition: bool, message: str) -> None:
    if not condition:
        print(f"Workspace baseline verification failed: {message}", file=sys.stderr)
        raise SystemExit(1)


for section, state in (("Models", "models"), ("Chat", "chat")):
    require(section in UI and f'setTab("{state}")' in UI,
            f"{section} navigation is missing.")

require("Model Lab" not in UI and 'tab === "lab"' not in UI,
        "The removed Model Lab interface is still present.")
require(not re.search(r"\b(?:workflows?|projects?)\b", UI, re.IGNORECASE),
        "Unrequested Projects or Workflows UI has appeared in App.jsx.")
require('CREATE TABLE IF NOT EXISTS conversations' in BACKEND,
        "Conversation persistence table is missing.")
require('CREATE TABLE IF NOT EXISTS model_settings' in BACKEND,
        "Persistent per-model settings table is missing.")
require('@app.get("/api/models/settings")' in BACKEND,
        "Model profile retrieval endpoint is missing.")
require('@app.put("/api/models/settings")' in BACKEND,
        "Model profile save endpoint is missing.")
require('@app.post("/api/models/settings/reset")' in BACKEND,
        "Model profile reset endpoint is missing.")
require('tab === "models" ? (' in UI,
        "Dedicated Models page is missing.")
for feature in ("saveModelProfile", "loadSelectedModel", "unloadSelectedModel",
                "importModelProfile", "exportModelProfile", "captureLoadedLoadSettings"):
    require(feature in UI, f"Models page feature is missing: {feature}.")
require('@app.post("/api/models/import-folder")' in BACKEND and "filedialog.askdirectory" in BACKEND,
        "Native model-folder selection and import are missing.")
require('"--copy"' in BACKEND and 'find_lms_executable' in BACKEND,
        "Model imports do not preserve source files or locate the LM Studio CLI.")
require("reasoning_budget_tokens" in UI and "reasoning_budget_tokens" in BACKEND,
        "The numeric per-model reasoning budget profile setting is missing.")
WORKER = (ROOT / "frontend" / "scripts" / "lmstudio_chat_worker.mjs").read_text(encoding="utf-8")
require('"@lmstudio/sdk"' in (ROOT / "frontend" / "package.json").read_text(encoding="utf-8"),
        "The official LM Studio SDK dependency is missing.")
require("reasoningBudget:" in WORKER and "model.respond(" in WORKER and "model.act(" in WORKER,
        "The native SDK worker does not apply numeric reasoning budgets to both response paths.")
require("Chat.from(messages)" in WORKER and "model.respond(chat" in WORKER and "model.act(chat" in WORKER,
        "The native SDK worker must use a documented Chat input for responses and tool actions.")
require("resolveLmStudioApiToken" in WORKER and (ROOT / "frontend" / "scripts" / "lmstudio_auth.mjs").is_file(),
        "SDK authentication is not validated against LM Studio API-token requirements.")
require("format_mcp_permission_error" in BACKEND,
        "Native REST MCP permission failures do not include LM Studio setup guidance.")
require("sdk_smoke_test.mjs" in (ROOT / "frontend" / "package.json").read_text(encoding="utf-8"),
        "The native SDK worker does not apply numeric reasoning budgets to both response paths.")
require("openAvailablePluginSessions" in WORKER and "maxPredictionRounds" in WORKER
        and "client.plugins.pluginTools(" in (ROOT / "frontend" / "scripts" / "lmstudio_plugins.mjs").read_text(encoding="utf-8"),
        "The native SDK worker does not isolate MCP session setup while retaining tool execution.")
require("openAvailablePluginSessions" in WORKER and "lmstudio_plugins.mjs" in WORKER,
        "A denied MCP session must not block model inference.")
require("lmstudio_plugins.test.mjs" in (ROOT / "frontend" / "package.json").read_text(encoding="utf-8"),
        "MCP session isolation tests are not part of frontend verification.")
require("denied_mcp_integration" in BACKEND,
        "Native REST chat does not isolate explicitly denied MCP plugin IDs.")
require("LMSTUDIO_CHAT_WORKER" in BACKEND and "asyncio.create_subprocess_exec" in BACKEND,
        "The backend does not invoke the native SDK chat worker.")
require('@app.get("/api/runtime/auth")' in BACKEND and '@app.put("/api/runtime/auth")' in BACKEND,
        "Local runtime API-token management endpoints are missing.")
require("saved_runtime_api_key" in BACKEND and "runtime-auth.json" in BACKEND,
        "The runtime API token is not stored in Workspace's private local data.")
require("plugin_permission_denied" not in BACKEND,
        "The old silent MCP permission fallback is still present.")
require('settings: ModelGenerationSettings' in BACKEND,
        "Chat requests do not accept model generation settings.")
require('chat_settings.temperature' in BACKEND and 'chat_settings.max_output_tokens' in BACKEND,
        "Chat does not apply saved generation settings.")
require('@app.get("/api/conversations")' in BACKEND,
        "Conversation history API is missing.")
require('@app.get("/api/conversations/{conversation_id}")' in BACKEND,
        "Conversation restore API is missing.")
require("native_response_id" in BACKEND,
        "Native conversation thread state is missing.")
require("llmster" in README.lower() and "stage 2" in README.lower(),
        "Runtime migration boundary is undocumented.")
require("normalizeRuntimeSnapshot" in RUNTIME_NORMALIZER,
        "Runtime metadata normalizer is missing.")
require("normalizeRuntimeSnapshot" in UI,
        "Model refresh does not normalize runtime metadata.")
require("formatQuantization(item.quantization)" in UI,
        "Structured quantization metadata is rendered directly instead of as text.")
require("WorkspaceErrorBoundary" in MAIN and "workspace-fatal-error" in MAIN,
        "UI render errors do not have a visible recovery screen.")
require('call "%~dp0setup.bat" /auto' in START,
        "start.bat no longer runs setup.bat automatically.")
require('set "NEEDS_SETUP=0"' in START and r"frontend\node_modules" in START,
        "Launcher does not detect incomplete frontend setup.")
require('call npm --prefix frontend ls react react-dom vite @vitejs/plugin-react @lmstudio/sdk --depth=0' in START,
        "Launcher does not detect an incomplete frontend dependency installation.")
require('if /i "%~1"=="/auto" set "SETUP_AUTOMATED=1"' in SETUP,
        "setup.bat does not support noninteractive automatic mode.")
require('if "%SETUP_AUTOMATED%"=="0" pause' in SETUP,
        "Manual setup pause / automated setup behavior is missing.")


print("Workspace baseline verified: Models + Chat; folder model import; per-model profiles; numeric reasoning; native MCP sessions; local API-token handling.")
