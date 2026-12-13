from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
import os

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "UNIFIED-PROJECT-Workspace-v1.0.0.zip"
ARCHIVE_ROOT = "UNIFIED-PROJECT-Workspace"
INCLUDE = (
    "README.md", ".gitignore", ".env.example", "setup.bat", "start.bat",
    "run-backend.bat", "run-frontend.bat", "backend", "frontend", "tools",
)
SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", "data", "coverage",
}
SKIP_SUFFIXES = {".pyc", ".pyo"}
SKIP_NAMES = {".env", "npm-debug.log", "UNIFIED-PROJECT-Workspace-v1.0.0.zip"}


def should_skip(path: Path) -> bool:
    return (
        any(part in SKIP_DIRS for part in path.parts)
        or path.name in SKIP_NAMES
        or path.suffix.lower() in SKIP_SUFFIXES
        or path.name.endswith((".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm"))
    )


sha = os.environ.get("WORKSPACE_SOURCE_SHA", "unknown")
info = (
    "UNIFIED PROJECT — Workspace v1.0.0 build\n"
    f"Repository commit: {sha}\n"
    "Primary areas: Models and Chat; numeric reasoning budgets via the SDK; MCP-only integrations via native REST; combined reasoning and MCP via SDK tool sessions.\n"
    "Model settings are stored in the Workspace database, keyed by model identifier.\n"
    "Conversation history and model profiles are local Workspace data.\n"
    "Runtime remains LM Studio. No llmster installation or migration is included.\n"
    "Runtime server startup remains external until the Stage 2 runtime integration.\n"
)
with ZipFile(OUTPUT, "w", ZIP_DEFLATED, compresslevel=9) as archive:
    archive.writestr(f"{ARCHIVE_ROOT}/BUILD-INFO.txt", info)
    for item in INCLUDE:
        source = ROOT / item
        if not source.exists():
            continue
        if source.is_file():
            if not should_skip(source.relative_to(ROOT)):
                archive.write(source, f"{ARCHIVE_ROOT}/{item}")
            continue
        for path in source.rglob("*"):
            relative = path.relative_to(ROOT)
            if not should_skip(relative) and path.is_file():
                archive.write(path, f"{ARCHIVE_ROOT}/{relative.as_posix()}")

print(f"Created {OUTPUT.name} ({OUTPUT.stat().st_size:,} bytes)")
