from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")
BACKEND = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")

def require(condition: bool, message: str) -> None:
    if not condition:
        print(f"Baseline verification failed: {message}", file=sys.stderr)
        raise SystemExit(1)

require("Model Lab" in UI and 'setTab("lab")' in UI, "Model Lab navigation is missing.")
require(re.search(r"Chat\s*</button>", UI) is not None and 'setTab("chat")' in UI, "Chat navigation is missing.")
require(not re.search(r"\b(?:workflows?|projects?)\b", UI, re.IGNORECASE),
        "Unrequested Projects or Workflows UI has appeared in App.jsx.")
require("CREATE TABLE IF NOT EXISTS conversations" in BACKEND, "Conversation persistence table is missing.")
require('@app.get("/api/conversations")' in BACKEND, "Conversation history API is missing.")
require('@app.get("/api/conversations/{conversation_id}")' in BACKEND, "Conversation restore API is missing.")
require("native_response_id" in BACKEND, "Native conversation thread state is missing.")
require("rebuilds context" in README.lower(), "Conversation context continuity is undocumented.")

print("Product baseline verified: Chat + Model Lab; persistent conversation context; no Projects or Workflows UI.")
