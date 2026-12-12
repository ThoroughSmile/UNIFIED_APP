from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile
import os

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "Local-AI-Workspace-stage1-baseline.zip"
ARCHIVE_ROOT = "Local-AI-Workspace"
INCLUDE = ("README.md", ".gitignore", ".env.example", "setup.bat", "start.bat",
           "run-backend.bat", "run-frontend.bat", "backend", "frontend")
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "data"}
SKIP_SUFFIXES = {".pyc", ".pyo"}
SKIP_NAMES = {".env", "npm-debug.log"}

def should_skip(path: Path) -> bool:
    return (any(part in SKIP_DIRS for part in path.parts)
            or path.name in SKIP_NAMES
            or path.suffix.lower() in SKIP_SUFFIXES
            or path.name.endswith((".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm")))

sha = os.environ.get("WORKSPACE_BASELINE_SHA", "unknown")
info = (
    "Local AI Workspace — Stage 1 canonical source baseline\n"
    f"Repository commit: {sha}\n"
    "Navigation: Chat and Model Lab only.\n"
    "Conversation history is persisted and restores context; Projects and Workflows UI are not included.\n"
    "Runtime remains LM Studio. No llmster migration is included.\n"
)
with ZipFile(OUTPUT, "w", ZIP_DEFLATED, compresslevel=9) as archive:
    archive.writestr(f"{ARCHIVE_ROOT}/BASELINE-INFO.txt", info)
    for item in INCLUDE:
        source = ROOT / item
        if not source.exists():
            continue
        if source.is_file():
            archive.write(source, f"{ARCHIVE_ROOT}/{item}")
            continue
        for path in source.rglob("*"):
            if not should_skip(path.relative_to(ROOT)) and path.is_file():
                archive.write(path, f"{ARCHIVE_ROOT}/{path.relative_to(ROOT).as_posix()}")
print(f"Created {OUTPUT.name} ({OUTPUT.stat().st_size:,} bytes)")
