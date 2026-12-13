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
require("plugin_permission_denied" in BACKEND and "chatWarning" in UI,
        "Chat does not recover from a denied optional MCP plugin.")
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
require('call npm --prefix frontend ls react react-dom vite @vitejs/plugin-react --depth=0' in START,
        "Launcher does not detect an incomplete frontend dependency installation.")
require('if /i "%~1"=="/auto" set "SETUP_AUTOMATED=1"' in SETUP,
        "setup.bat does not support noninteractive automatic mode.")
require('if "%SETUP_AUTOMATED%"=="0" pause' in SETUP,
        "Manual setup pause / automated setup behavior is missing.")


print("Workspace baseline verified: Models + Chat; model-folder import; per-model profiles; saved conversations; LM Studio runtime retained.")
