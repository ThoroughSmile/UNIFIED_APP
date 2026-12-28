from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


from native_inference_runtime import (
    NATIVE_Q4_LLAMA_CPP_REVISION,
    NATIVE_Q4_MANIFEST_FIELDS,
    NATIVE_Q4_PACKAGE_LICENSE,
    NativeInferenceRuntimeError,
    NativeInferenceRuntimeManager,
)


class ModelStoreFixture:
    def __init__(self, root: Path):
        self.models_directory = root / "models"
        self.models_directory.mkdir()
        (self.models_directory / "qwen35-0.8b-Q4_K_M.gguf").write_bytes(b"GGUF" + bytes(128))

    def resolve_model(self, model_id: str) -> Path:
        path = (self.models_directory / model_id).resolve(strict=True)
        if not path.is_relative_to(self.models_directory.resolve()) or not path.is_file():
            raise ValueError("Model path is invalid.")
        return path


class NativeRuntimePackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workspace-native-runtime-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.models = ModelStoreFixture(self.root)
        self.manager = NativeInferenceRuntimeManager(self.root / "workspace-data", self.models)
        self.package = self.root / "package"
        self.bin = self.package / "bin"
        self.bin.mkdir(parents=True)
        self.extension = ".exe" if os.name == "nt" else ""
        self.platform_id = f"{platform.system().casefold()}-x64"
        self._write_package()

    def _write_package(self):
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        files = {}
        for name in (f"inference_daemon{self.extension}", f"inference_server{self.extension}"):
            payload = signature + (name.encode("ascii") * 8)
            path = self.bin / name
            path.write_bytes(payload)
            if os.name != "nt":
                path.chmod(path.stat().st_mode | 0o111)
            files[name] = {
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
        manifest = {
            "format_version": 1,
            "engine": "custom-inference-engine",
            "version": "0.1.0-test",
            "platform": self.platform_id,
            "backend": "cpu",
            "model": "qwen3.5-0.8b",
            "max_context": 32768,
            "files": files,
        }
        (self.package / "runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_status_reports_current_custom_package_as_cpu_only(self):
        self.manager.install_package(self.package)
        status = self.manager.status()
        self.assertEqual(status["backend"], "cpu")
        self.assertFalse(status["gpu_supported"])

    def _enable_native_q4_manifest(self, *, valid: bool = True):
        license_path = self.bin / "licenses" / "qwen35-cpu-MIT.txt"
        license_path.parent.mkdir(parents=True)
        license_path.write_text("Pinned Qwen35 CPU MIT license fixture.\\n", encoding="utf-8")
        manifest_path = self.package / "runtime-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"][NATIVE_Q4_PACKAGE_LICENSE] = {
            "size": license_path.stat().st_size,
            "sha256": hashlib.sha256(license_path.read_bytes()).hexdigest(),
        }
        descriptor = dict(NATIVE_Q4_MANIFEST_FIELDS)
        if not valid:
            descriptor["source_revision"] = "unrecognized-revision"
        manifest["cpu_engine"] = "llama.cpp"
        manifest["cpu_engine_revision"] = NATIVE_Q4_LLAMA_CPP_REVISION
        manifest["optional_cpu_engines"] = [descriptor]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_native_q4_package_import_copies_and_advertises_the_pinned_engine(self):
        self._enable_native_q4_manifest()
        status = self.manager.install_package(self.package)
        self.assertTrue(status["native_q4_available"])
        self.assertFalse(status["native_q4_model_ready"])
        installed_license = (
            Path(status["install_directory"]) / "bin" / "licenses" / "qwen35-cpu-MIT.txt"
        )
        self.assertTrue(installed_license.is_file())

    def test_invalid_native_q4_descriptor_is_rejected(self):
        self._enable_native_q4_manifest(valid=False)
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "optional native-Q4"):
            self.manager.install_package(self.package)

    def test_native_q4_package_launches_the_native_backend_explicitly(self):
        self._enable_native_q4_manifest()
        self.manager.install_package(self.package)
        q4_directory = self.root / "verified-q4-model"
        q4_directory.mkdir()
        (q4_directory / "model.q35h").write_bytes(b"fixture")

        class FakeProcess:
            pid = 999_999_999

            def __init__(self):
                self.stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def kill(self):
                self.stopped = True

            def wait(self, timeout=None):
                self.stopped = True
                return 0

        self.manager.process_factory = Mock(return_value=FakeProcess())
        with (
            patch.object(self.manager, "_ensure_native_q4_model", return_value=q4_directory),
            patch.object(self.manager, "_probe_health", return_value=True),
            patch.object(self.manager, "_write_process_record"),
            patch.object(self.manager, "_free_loopback_port", return_value=43219),
        ):
            result = self.manager.start_model("qwen35-0.8b-Q4_K_M.gguf", context_length=4096)
        arguments = self.manager.process_factory.call_args.args[0]
        self.assertIn("--native-q4-model-dir", arguments)
        self.assertIn(str(q4_directory), arguments)
        self.assertIn("--native-q4-weights", arguments)
        self.assertIn(str(q4_directory / "model.q35h"), arguments)
        self.assertIn("--threads", arguments)
        self.assertEqual(result["load_config"]["active_cpu_engine"], "qwen35-native-q4")
        self.assertEqual(result["load_config"]["runtime_mode"], "new1-native-q4-cpu")
        self.manager.stop()

    def test_legacy_package_keeps_the_llama_cpp_daemon_path(self):
        self.manager.install_package(self.package)

        class FakeProcess:
            pid = 999_999_998

            def __init__(self):
                self.stopped = False

            def poll(self):
                return 0 if self.stopped else None

            def terminate(self):
                self.stopped = True

            def kill(self):
                self.stopped = True

            def wait(self, timeout=None):
                self.stopped = True
                return 0

        self.manager.process_factory = Mock(return_value=FakeProcess())
        with (
            patch.object(self.manager, "_ensure_native_q4_model") as ensure_q4,
            patch.object(self.manager, "_probe_health", return_value=True),
            patch.object(self.manager, "_write_process_record"),
            patch.object(self.manager, "_free_loopback_port", return_value=43220),
        ):
            result = self.manager.start_model("qwen35-0.8b-Q4_K_M.gguf", context_length=4096)
        arguments = self.manager.process_factory.call_args.args[0]
        self.assertNotIn("--native-q4-model-dir", arguments)
        self.assertEqual(result["load_config"]["active_cpu_engine"], "llama.cpp")
        self.assertEqual(result["load_config"]["runtime_mode"], "new1-llama.cpp-cpu")
        ensure_q4.assert_not_called()
        self.manager.stop()

    def test_install_verifies_package_and_persists_provider_choice(self):
        status = self.manager.install_package(self.package)
        self.assertTrue(status["installed"])
        self.assertEqual(status["runtime_version"], "0.1.0-test")
        self.assertEqual(status["max_context_length"], 32768)
        self.assertEqual(self.manager.selected_provider, "llama_cpp")

        selection = self.manager.select_provider("native_inference")
        self.assertEqual(selection["provider"], "native_inference")
        restored = NativeInferenceRuntimeManager(self.root / "workspace-data", self.models)
        self.assertEqual(restored.selected_provider, "native_inference")
        self.assertTrue(restored.status()["installed"])

    def test_package_hash_mismatch_is_rejected(self):
        server = self.bin / f"inference_server{self.extension}"
        server.write_bytes(server.read_bytes() + b"tampered")
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "failed verification"):
            self.manager.install_package(self.package)
        self.assertFalse(self.manager.installed)

    def test_wrong_platform_is_rejected(self):
        manifest_path = self.package / "runtime-manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["platform"] = "other-platform"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "not " + self.platform_id):
            self.manager.install_package(self.package)

    def test_saved_native_provider_falls_back_to_llama_cpp_when_package_is_missing(self):
        provider_config = self.root / "workspace-data" / "runtime-provider.json"
        provider_config.parent.mkdir(parents=True, exist_ok=True)
        provider_config.write_text(json.dumps({"provider": "native_inference"}), encoding="utf-8")

        restored = NativeInferenceRuntimeManager(
            self.root / "workspace-data",
            self.models,
        )

        self.assertEqual(restored.selected_provider, "llama_cpp")
        self.assertEqual(
            json.loads(provider_config.read_text(encoding="utf-8"))["provider"],
            "llama_cpp",
        )

    def test_unavailable_native_provider_cannot_be_selected(self):
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "Import"):
            self.manager.select_provider("native_inference")

    def test_unknown_provider_is_rejected(self):
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "supported inference"):
            self.manager.select_provider("unknown")


if __name__ == "__main__":
    unittest.main()
