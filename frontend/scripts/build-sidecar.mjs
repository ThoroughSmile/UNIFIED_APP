import { spawnSync } from "node:child_process";
import process from "node:process";

const pythonCandidates = process.platform === "win32"
  ? [["python", []], ["py", ["-3"]]]
  : [["python3", []], ["python", []]];

for (const [executable, prefixArgs] of pythonCandidates) {
  const result = spawnSync(
    executable,
    [...prefixArgs, "../backend/build_sidecar.py"],
    { cwd: process.cwd(), stdio: "inherit", shell: false }
  );

  if (result.error?.code === "ENOENT") continue;
  if (result.error) {
    console.error(`Could not start ${executable}: ${result.error.message}`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}

console.error("Python 3 was not found. Install Python 3.11+ to build the desktop sidecar.");
process.exit(1);
