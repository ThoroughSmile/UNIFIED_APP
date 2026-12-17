import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import process from "node:process";

const frontendDirectory = fileURLToPath(new URL("../", import.meta.url));
const backendDirectory = fileURLToPath(new URL("../../backend/", import.meta.url));
const entryPoint = path.join(backendDirectory, "build_sidecar.py");
const virtualEnvironmentPython = process.platform === "win32"
  ? path.join(backendDirectory, ".venv", "Scripts", "python.exe")
  : path.join(backendDirectory, ".venv", "bin", "python");

const pythonCandidates = process.platform === "win32"
  ? [
      [virtualEnvironmentPython, []],
      ["python", []],
      ["py", ["-3"]],
    ]
  : [
      [virtualEnvironmentPython, []],
      ["python3", []],
      ["python", []],
    ];

for (const [executable, prefixArgs] of pythonCandidates) {
  const result = spawnSync(
    executable,
    [...prefixArgs, entryPoint],
    { cwd: frontendDirectory, stdio: "inherit", shell: false },
  );

  if (result.error?.code === "ENOENT") continue;
  if (result.error) {
    console.error(`Could not start ${executable}: ${result.error.message}`);
    process.exit(1);
  }
  if (result.signal) {
    console.error(`The backend sidecar build was interrupted (${result.signal}).`);
    process.exit(1);
  }
  process.exit(result.status ?? 1);
}

console.error(
  "Python 3 was not found. Run setup.bat to create the project environment and install sidecar build dependencies.",
);
process.exit(1);
