from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from native_inference_runtime import NativeInferenceRuntimeManager


class ValidationModelStore:
    def __init__(self, root: Path):
        self.models_directory = root / "models"
        self.models_directory.mkdir(parents=True)

    def resolve_model(self, model_id: str) -> Path:
        raise ValueError("This package-import acceptance test does not load a model.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Import-test a real Workspace runtime ZIP.")
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--expected-engine", required=True)
    parser.add_argument("--expected-api", required=True)
    args = parser.parse_args()

    archive = args.archive.expanduser().resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="workspace-runtime-package-acceptance-") as temporary:
        root = Path(temporary)
        model_store = ValidationModelStore(root)
        manager = NativeInferenceRuntimeManager(root / "workspace-data", model_store)
        status = manager.install_package(archive)
        if not status.get("installed"):
            raise SystemExit("The package manager did not report a successful installation.")
        if status.get("engine_id") != args.expected_engine:
            raise SystemExit(
                f"Expected engine {args.expected_engine!r}, received {status.get('engine_id')!r}."
            )
        if status.get("api_mode") != args.expected_api:
            raise SystemExit(
                f"Expected API {args.expected_api!r}, received {status.get('api_mode')!r}."
            )
        print(
            "PASS: real package imported and verified; "
            f"engine={status['engine_id']}, protocol={status['api_mode']}, "
            f"version={status['runtime_version']}."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
