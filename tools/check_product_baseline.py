from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")
BACKEND = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")


def require(condition: bool, message: str) -> None:
    if not condition:
        print(f"Workspace baseline verification failed: {message}", file=sys.stderr)
        raise SystemExit(1)


for section, state in (("Models", "models"), ("Model Lab", "lab"), ("Chat", "chat")):
    require(section in UI and f'setTab("{state}")' in UI,
            f"{section} navigation is missing.")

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

print("Workspace baseline verified: Models + Model Lab + Chat; persistent model profiles; saved conversations; LM Studio runtime retained.")
