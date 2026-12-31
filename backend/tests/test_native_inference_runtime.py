from __future__ import annotations

import hashlib
import json
import os
import platform
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from native_inference_runtime import (
    NativeInferenceRuntimeError,
    NativeInferenceRuntimeManager,
    _package_extraction_budget,
    _validate_package_extraction_size,
)


class ModelStoreFixture:
    def __init__(self, root: Path):
        self.models_directory = root / "models"
        self.models_directory.mkdir()
        (self.models_directory / "small-test.gguf").write_bytes(b"GGUF" + bytes(128))

    def add_gguf_model(self, name: str, *, architecture="qwen35", embedding_length=1024,
                       block_count=25, nextn_predict_layers=1, feed_forward_length=3584,
                       native_compatible=False) -> Path:
        def gguf_string(value: str) -> bytes:
            encoded = value.encode("utf-8")
            return struct.pack("<Q", len(encoded)) + encoded

        entries = [
            gguf_string("general.architecture") + struct.pack("<I", 8) + gguf_string(architecture),
        ]
        prefix = architecture + "."
        for key, value in (
            ("embedding_length", embedding_length),
            ("block_count", block_count),
            ("nextn_predict_layers", nextn_predict_layers),
            ("feed_forward_length", feed_forward_length),
        ):
            entries.append(
                gguf_string(prefix + key) + struct.pack("<I", 4) + struct.pack("<I", value)
            )
        if native_compatible:
            for key, value in (
                ("context_length", 262144),
                ("attention.head_count", 8),
                ("attention.head_count_kv", 2),
                ("attention.key_length", 256),
                ("attention.value_length", 256),
                ("rope.dimension_count", 64),
                ("ssm.conv_kernel", 4),
                ("ssm.inner_size", 2048),
                ("ssm.state_size", 128),
                ("ssm.time_step_rank", 16),
                ("ssm.group_count", 16),
                ("full_attention_interval", 4),
            ):
                entries.append(
                    gguf_string(prefix + key) + struct.pack("<I", 4) + struct.pack("<I", value)
                )
            for key, value in (
                ("rope.freq_base", 1.0e7),
                ("attention.layer_norm_rms_epsilon", 1.0e-6),
            ):
                entries.append(
                    gguf_string(prefix + key) + struct.pack("<I", 12) + struct.pack("<d", value)
                )
            sections = [11, 11, 10, 0]
            entries.append(
                gguf_string(prefix + "rope.dimension_sections")
                + struct.pack("<IIQ", 9, 4, len(sections))
                + struct.pack("<" + "I" * len(sections), *sections)
            )

        # Include a variable-length string array before tensor data to exercise bounded array skipping.
        token_count = 248320 if native_compatible else 2
        token_values = struct.pack("<Q", 0) * token_count if native_compatible else (
            gguf_string("one") + gguf_string("two")
        )
        entries.append(
            gguf_string("tokenizer.ggml.tokens")
            + struct.pack("<IIQ", 9, 8, token_count)
            + token_values
        )
        path = self.models_directory / name
        path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, len(entries)) + b"".join(entries))
        return path

    def resolve_model(self, model_id: str) -> Path:
        path = (self.models_directory / model_id).resolve(strict=True)
        if not path.is_relative_to(self.models_directory.resolve()) or not path.is_file():
            raise ValueError("Model path is invalid.")
        return path


class FakeProcess:
    pid = 987654321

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


class WorkspaceRuntimePackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workspace-generic-runtime-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.models = ModelStoreFixture(self.root)
        self.data = self.root / "workspace-data"
        self.manager = NativeInferenceRuntimeManager(self.data, self.models)
        self.extension = ".exe" if os.name == "nt" else ""
        self.platform_id = f"{platform.system().casefold()}-x64"
        self.package = self.root / "portable-engine.zip"
        self._write_package()

    def _write_package(self, *, engine_id="different-engine", version="2.3.1", protocol="workspace_runtime_v1",
                       executable_name=None, tamper_after_manifest=False, malicious_path=None, platform_id=None,
                       model_profile=None, fallback_arguments=None, arguments=None):
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        executable_name = executable_name or f"engine-host{self.extension}"
        daemon_name = f"engine-worker{self.extension}"
        files = {}
        payloads = {
            f"bin/{executable_name}": signature + b"portable generic server",
            f"bin/{daemon_name}": signature + b"portable generic worker",
        }
        if fallback_arguments is not None:
            payloads[f"bin/llama-server{self.extension}"] = signature + b"portable llama.cpp fallback"
        for relative, payload in payloads.items():
            files[relative] = {"size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}
        manifest = {
            "format_version": 1,
            "engine_id": engine_id,
            "name": "Completely Different Engine",
            "version": version,
            "platform": platform_id or self.platform_id,
            "protocol": protocol,
            "executable": f"bin/{executable_name}",
            "arguments": arguments or [
                "--worker", "{package}/bin/" + daemon_name,
                "--model", "{model_path}",
                "--model-id", "{model_id}",
                "--host", "{host}",
                "--port", "{port}",
                "--context", "{context_length}",
            ],
            "model_formats": ["gguf"],
            "max_context": 65536,
            "backend": "cpu",
            "capabilities": {
                "tasks": ["chat"],
                "input_modalities": ["text"],
                "output_modalities": ["text"],
                "chat_options": ["temperature", "top_p", "top_k", "max_output_tokens"],
                "model_load_options": ["context_length", "threads"],
                "tool_calling": False,
                "streaming": True,
            },
            "assets": [],
            "files": files,
        }
        if model_profile is not None:
            manifest["model_profile"] = model_profile
            manifest["assets"] = [{
                "id": "native_q4",
                "kind": "huggingface_snapshot",
                "repository": "danmoreng/Qwen3.5-0.8B-H128-Q4-G32-DOT4",
                "revision": "cf942cf357deac8ae012b5936edf9c25e007c0ee",
                "files": ["model.q35h"],
            }]
        if fallback_arguments is not None:
            manifest["fallback_engine"] = "llama.cpp"
            manifest["fallback_arguments"] = fallback_arguments
        with zipfile.ZipFile(self.package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("workspace-runtime.json", json.dumps(manifest))
            for relative, payload in payloads.items():
                if tamper_after_manifest and relative.endswith(executable_name):
                    payload += b"tampered"
                archive.writestr(relative, payload)
            if malicious_path:
                archive.writestr(malicious_path, b"escape")
        return manifest

    def test_imports_a_generic_zip_with_unfamiliar_executable_names(self):
        self.manager.install_package(self.package)
        status = self.manager.status()
        self.assertTrue(status["installed"])
        self.assertEqual(status["engine_id"], "different-engine")
        self.assertEqual(status["engine_name"], "Completely Different Engine")
        self.assertEqual(status["runtime_version"], "2.3.1")
        self.assertEqual(status["api_mode"], "workspace_runtime_v1")
        self.assertEqual(status["max_context_length"], 65536)

    def test_imports_github_source_zip_with_single_top_level_folder(self):
        manifest = self._write_package()
        with zipfile.ZipFile(self.package, "r") as source:
            members = [(item.filename, source.read(item)) for item in source.infolist()]

        github_archive = self.root / "NEW_1-main.zip"
        with zipfile.ZipFile(github_archive, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("NEW_1-main/", b"")
            for name, payload in members:
                archive.writestr("NEW_1-main/" + name, payload)
            archive.writestr("NEW_1-main/README.md", b"Repository source snapshot")
            archive.writestr("NEW_1-main/.gitmodules", b"[submodule]")
            archive.writestr("NEW_1-main/src/placeholder.cpp", b"source file")

        self.manager.install_package(github_archive)
        status = self.manager.status()
        self.assertTrue(status["installed"])
        self.assertEqual(status["engine_id"], manifest["engine_id"])
        installed_root = self.manager._current_directory()
        self.assertIsNotNone(installed_root)
        self.assertTrue((installed_root / "bin" / f"engine-host{self.extension}").is_file())
        self.assertFalse((installed_root / "README.md").exists())
        self.assertFalse((installed_root / "src").exists())

    def test_openai_compatible_package_protocol_is_accepted(self):
        self._write_package(protocol="openai_compatible")
        self.manager.install_package(self.package)
        self.assertEqual(self.manager.status()["api_mode"], "openai_compatible")

    def test_imports_plain_ik_llama_server_zip_without_workspace_manifest(self):
        server_name = f"ik-llama-server{self.extension}"
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        package = self.root / "ik-llama-server.zip"
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"bin/{server_name}", signature + b"IK llama server binary")
            archive.writestr("bin/ggml.dll" if os.name == "nt" else "bin/libggml.so", b"companion runtime")
            archive.writestr(
                "bin/ggml-vulkan.dll" if os.name == "nt" else "bin/libggml-vulkan.so",
                b"Vulkan backend marker",
            )

        self.manager.install_package(package)
        status = self.manager.status()
        self.assertTrue(status["installed"])
        self.assertEqual(status["engine_id"], "ik-llama-server")
        self.assertEqual(status["api_mode"], "openai_compatible")
        self.assertEqual(status["backend"], "vulkan")

        manifest = self.manager._manifest()
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["executable"], f"bin/{server_name}")
        self.assertEqual(
            manifest["arguments"],
            [
                "--model", "{model_path}",
                "--host", "{host}",
                "--port", "{port}",
                "--ctx-size", "{context_length}",
                "--threads", "{threads}",
                "--alias", "{model_id}",
            ],
        )
        self.assertGreaterEqual(len(manifest["files"]), 3)

    def test_plain_llama_server_zip_rejects_ambiguous_executables(self):
        server_name = f"llama-server{self.extension}"
        ik_server_name = f"ik-llama-server{self.extension}"
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        package = self.root / "ambiguous-llama-server.zip"
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"bin/{server_name}", signature + b"one server")
            archive.writestr(f"alternate/{ik_server_name}", signature + b"another server")

        with self.assertRaisesRegex(NativeInferenceRuntimeError, "more than one llama-server"):
            self.manager.install_package(package)
        self.assertFalse(self.manager.installed)


    def test_imports_plain_llama_server_zip_without_workspace_manifest(self):
        server_name = f"llama-server{self.extension}"
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        package = self.root / "llama-server.zip"
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"bin/{server_name}", signature + b"llama.cpp server binary")
            archive.writestr("bin/ggml.dll" if os.name == "nt" else "bin/libggml.so", b"companion runtime")

        self.manager.install_package(package)
        status = self.manager.status()
        self.assertTrue(status["installed"])
        self.assertEqual(status["engine_id"], "llama-server")
        self.assertEqual(status["api_mode"], "openai_compatible")
        self.assertEqual(status["backend"], "cpu")
        self.assertEqual(self.manager._manifest()["executable"], f"bin/{server_name}")

    def test_verified_native_asset_cache_skips_rehash_until_file_identity_changes(self):
        from native_inference_runtime import _validate_asset_cache_directory

        cache = self.root / "asset-cache"
        cache.mkdir()
        payload = b"verified native model weights"
        weight = cache / "model.q35h"
        weight.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        checksum_path = cache / "SHA256SUMS"
        checksum_path.write_text(f"{digest}  model.q35h\n", encoding="utf-8")

        self.assertTrue(_validate_asset_cache_directory(
            cache,
            asset_id="native_q4",
            revision="pinned-revision",
            checksum_name="SHA256SUMS",
            expected_files={"model.q35h"},
            required_hashes={"model.q35h": digest},
            max_file_bytes=1024,
            max_total_bytes=2048,
        ))

        # A second load with unchanged file identity must not read/hash the
        # large weights again.
        with patch("native_inference_runtime._sha256", side_effect=AssertionError("unexpected full rehash")):
            self.assertTrue(_validate_asset_cache_directory(
                cache,
                asset_id="native_q4",
                revision="pinned-revision",
                checksum_name="SHA256SUMS",
                expected_files={"model.q35h"},
                required_hashes={"model.q35h": digest},
                max_file_bytes=1024,
                max_total_bytes=2048,
            ))

        weight.write_bytes(b"tampered weights with same relative name")
        self.assertFalse(_validate_asset_cache_directory(
            cache,
            asset_id="native_q4",
            revision="pinned-revision",
            checksum_name="SHA256SUMS",
            expected_files={"model.q35h"},
            required_hashes={"model.q35h": digest},
            max_file_bytes=1024,
            max_total_bytes=2048,
        ))

    def test_native_load_progress_and_cancel_are_independent_of_runtime_lock(self):
        import threading

        self.manager._load_cancel_event = threading.Event()
        self.manager._set_load_progress(active=True, stage="downloading", message="Downloading weights…")
        progress = self.manager.load_progress()
        self.assertTrue(progress["active"])
        self.assertEqual(progress["stage"], "downloading")
        result = self.manager.cancel_load()
        self.assertTrue(result["cancelling"])
        self.assertTrue(self.manager._load_cancel_event.is_set())

    def test_native_cancel_reports_no_active_load(self):
        self.assertFalse(self.manager.cancel_load()["cancelling"])

    def test_archive_without_workspace_manifest_or_supported_server_is_rejected_cleanly(self):
        package = self.root / "unsupported-engine.zip"
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("README.txt", b"source archive only")
            archive.writestr(
                f"bin/unrelated-engine{self.extension}",
                b"MZ unrelated executable" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46)) + b"unrelated executable",
            )

        with self.assertRaisesRegex(NativeInferenceRuntimeError, "not a valid Workspace inference package"):
            self.manager.install_package(package)
        self.assertFalse(self.manager.installed)

    def test_package_size_uses_available_disk_space_not_a_fixed_one_gib_limit(self):
        gib = 1024 ** 3
        budget = _package_extraction_budget(4 * gib)
        self.assertGreater(budget, 2 * gib)
        self.assertEqual(_validate_package_extraction_size(2 * gib, 4 * gib), budget)
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "extracted space"):
            _validate_package_extraction_size(4 * gib, 4 * gib)

    def test_package_hash_mismatch_is_rejected(self):
        self._write_package(tamper_after_manifest=True)
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "failed verification"):
            self.manager.install_package(self.package)
        self.assertFalse(self.manager.installed)

    def test_zip_path_traversal_is_rejected_before_extraction(self):
        self._write_package(malicious_path="../outside.txt")
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "unsafe file path"):
            self.manager.install_package(self.package)
        self.assertFalse((self.root / "outside.txt").exists())

    def test_wrong_platform_and_unknown_protocol_are_rejected(self):
        self._write_package(platform_id="other-os-x64")
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "not a valid Workspace"):
            self.manager.install_package(self.package)

        self._write_package(protocol="undocumented_protocol")
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "not a valid Workspace"):
            self.manager.install_package(self.package)

    def test_custom_provider_is_default_and_persists_after_restart(self):
        self.assertEqual(self.manager.selected_provider, "native_inference")
        self.manager.install_package(self.package)
        self.assertEqual(self.manager.selected_provider, "native_inference")
        restored = NativeInferenceRuntimeManager(self.data, self.models)
        self.assertEqual(restored.selected_provider, "native_inference")
        self.assertTrue(restored.status()["installed"])

    def test_legacy_llama_provider_value_is_migrated_but_explicit_choice_persists(self):
        self.manager.provider_config_path.parent.mkdir(parents=True, exist_ok=True)
        self.manager.provider_config_path.write_text(
            json.dumps({"provider": "llama_cpp"}), encoding="utf-8"
        )
        restored = NativeInferenceRuntimeManager(self.data, self.models)
        self.assertEqual(restored.selected_provider, "native_inference")
        restored.select_provider("llama_cpp")
        explicit = NativeInferenceRuntimeManager(self.data, self.models)
        self.assertEqual(explicit.selected_provider, "llama_cpp")

    def test_custom_provider_cannot_be_selected_without_a_package(self):
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "Choose a custom inference package"):
            self.manager.select_provider("native_inference")

    def test_unknown_provider_is_rejected(self):
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "supported inference"):
            self.manager.select_provider("some_named_engine")

    def test_manifest_arguments_are_resolved_without_engine_specific_flags(self):
        self.manager.install_package(self.package)
        self.manager.select_provider("native_inference")
        process = FakeProcess()
        self.manager.process_factory = Mock(return_value=process)
        with (
            patch.object(self.manager, "_free_loopback_port", return_value=41234),
            patch.object(self.manager, "_probe_health", return_value=True),
            patch.object(self.manager, "_write_process_record"),
            patch.object(
                self.manager,
                "_ensure_manifest_assets",
                return_value={"native_q4": self.root / "native-q4-assets"},
            ) as ensure_assets,
        ):
            result = self.manager.start_model(
                "small-test.gguf",
                context_length=8192,
                concurrent_predictions=2,
                batch_size=256,
                ubatch_size=128,
            )
        command = self.manager.process_factory.call_args.args[0]
        self.assertTrue(command[0].endswith("engine-host" + self.extension))
        self.assertIn("--worker", command)
        self.assertIn(str(self.models.resolve_model("small-test.gguf")), command)
        self.assertIn("small-test.gguf", command)
        self.assertIn("127.0.0.1", command)
        self.assertIn("41234", command)
        self.assertIn("8192", command)
        self.assertFalse(any("{" in argument for argument in command))
        self.assertEqual(result["model_id"], "small-test.gguf")
        self.assertEqual(result["load_config"]["engine_id"], "different-engine")
        self.manager.stop()


    def test_generic_custom_manifest_never_launches_legacy_llama_fallback_arguments(self):
        self._write_package(
            fallback_arguments=[
                "--llama-server", "{package}/bin/llama-server" + self.extension,
                "--model", "{model_path}",
            ],
        )
        self.manager.install_package(self.package)
        self.manager.select_provider("native_inference")
        self.models.add_gguf_model("generic.gguf")
        validation = self.manager.validate_model("generic.gguf")
        self.assertEqual(validation["execution_backend"], "primary")
        self.assertNotIn("fallback_arguments", self.manager._manifest())
        self.manager.process_factory = Mock(return_value=FakeProcess())
        with (
            patch.object(self.manager, "_free_loopback_port", return_value=41234),
            patch.object(self.manager, "_probe_health", return_value=True),
            patch.object(self.manager, "_write_process_record"),
            patch.object(self.manager, "_ensure_manifest_assets", return_value={}),
        ):
            self.manager.start_model("generic.gguf")
        command = self.manager.process_factory.call_args.args[0]
        self.assertNotIn("--llama-server", command)
        self.assertTrue(command[0].endswith("engine-host" + self.extension))
        self.manager.stop()

    @staticmethod
    def _qwen35_08b_profile():
        return {
            "format": "gguf",
            "name": "Qwen3.5 0.8B",
            "architecture": "qwen35",
            "embedding_length": 1024,
            "decoder_blocks": 24,
            "feed_forward_length": 3584,
            "max_optional_nextn_layers": 1,
        }

    def _install_qwen35_profile(self, model_path: Path, *, profile_sha256=None):
        profile = self._qwen35_08b_profile()
        profile["model_sha256"] = profile_sha256 or hashlib.sha256(model_path.read_bytes()).hexdigest()
        self._write_package(
            engine_id="new1",
            model_profile=profile,
            arguments=[
                "--daemon", "{package}/bin/engine-worker" + self.extension,
                "--model", "{model_path}",
                "--model-id", "{model_id}",
                "--host", "{host}",
                "--port", "{port}",
                "--max-context", "{context_length}",
                "--native-q4-model-dir", "{asset:native_q4}",
                "--native-q4-weights", "{asset:native_q4}/model.q35h",
                "--threads", "{threads}",
            ],
            fallback_arguments=[
                "--llama-server", "{package}/bin/llama-server" + self.extension,
                "--model", "{model_path}",
                "--model-id", "{model_id}",
                "--host", "{host}",
                "--port", "{port}",
                "--max-context", "{context_length}",
                "--gpu-layers", "0",
                "--threads", "{threads}",
            ],
        )
        self.manager.install_package(self.package)
        self.manager.select_provider("native_inference")

    def test_qwen35_4b_is_rejected_without_starting_llama_cpp(self):
        self.models.add_gguf_model(
            "qwen35-4b.gguf",
            embedding_length=2560,
            block_count=40,
            nextn_predict_layers=1,
            feed_forward_length=5120,
            native_compatible=True,
        )
        self._install_qwen35_profile(self.models.resolve_model("qwen35-4b.gguf"))
        self.assertNotIn("fallback_arguments", self.manager._manifest())
        self.manager.process_factory = Mock()
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "will not route it to another backend"):
            self.manager.start_model("qwen35-4b.gguf", context_length=8192)
        self.manager.process_factory.assert_not_called()


    def test_qwen35_native_profile_accepts_08b_with_optional_mtp_block(self):
        model_path = self.models.add_gguf_model(
            "qwen35-08b.gguf",
            embedding_length=1024,
            block_count=25,
            nextn_predict_layers=1,
            feed_forward_length=3584,
            native_compatible=True,
        )
        self._install_qwen35_profile(model_path)
        validation = self.manager.validate_model("qwen35-08b.gguf", context_length=8192)
        self.assertTrue(validation["compatible"])
        self.assertEqual(validation["model_profile"], "Qwen3.5 0.8B")
        self.assertEqual(validation["execution_backend"], "native_q4")
        process = FakeProcess()
        self.manager.process_factory = Mock(return_value=process)
        with (
            patch.object(self.manager, "_free_loopback_port", return_value=41234),
            patch.object(self.manager, "_probe_health", return_value=True),
            patch.object(self.manager, "_write_process_record"),
            patch.object(
                self.manager,
                "_ensure_manifest_assets",
                return_value={"native_q4": self.root / "native-q4-assets"},
            ) as ensure_assets,
        ):
            result = self.manager.start_model("qwen35-08b.gguf", context_length=8192)
        self.assertEqual(result["model_id"], "qwen35-08b.gguf")
        self.assertEqual(result["load_config"]["execution_backend"], "native_q4")
        command = self.manager.process_factory.call_args.args[0]
        self.assertIn("--native-q4-model-dir", command)
        self.assertNotIn("--llama-server", command)
        ensure_assets.assert_called_once()
        self.manager.stop()

    def test_qwen35_metadata_lookalike_with_unpinned_tensor_payload_is_rejected(self):
        model_path = self.models.add_gguf_model(
            "qwen35-08b-different-quant.gguf",
            embedding_length=1024,
            block_count=25,
            nextn_predict_layers=1,
            feed_forward_length=3584,
            native_compatible=True,
        )
        self._install_qwen35_profile(model_path, profile_sha256="0" * 64)
        self.assertNotIn("fallback_arguments", self.manager._manifest())
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "will not route it to another backend"):
            self.manager.validate_model("qwen35-08b-different-quant.gguf", context_length=8192)

    def test_qwen35_native_profile_rejects_unrelated_architecture_without_fallback(self):
        model_path = self.models.add_gguf_model(
            "unrelated.gguf",
            architecture="llama",
            embedding_length=4096,
            block_count=32,
            nextn_predict_layers=0,
            feed_forward_length=11008,
        )
        self._install_qwen35_profile(model_path)
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "will not route it to another backend"):
            self.manager.validate_model("unrelated.gguf", context_length=8192)

    def test_qwen35_native_profile_rejects_truncated_gguf_metadata_cleanly(self):
        path = self.models.models_directory / "truncated.gguf"
        path.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 0, 1) + b"short")
        self._install_qwen35_profile(path)
        self.manager.process_factory = Mock()
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "GGUF metadata"):
            self.manager.start_model("truncated.gguf")
        self.manager.process_factory.assert_not_called()

    def test_package_must_be_selected_as_a_zip_file(self):
        folder = self.root / "folder"
        folder.mkdir()
        with self.assertRaisesRegex(NativeInferenceRuntimeError, "ZIP package"):
            self.manager.install_package(folder)


if __name__ == "__main__":
    unittest.main()
