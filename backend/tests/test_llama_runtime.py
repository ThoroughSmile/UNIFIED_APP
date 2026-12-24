import io
import os
import platform
import subprocess
import tarfile
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from llama_runtime import (
    LlamaCppRuntimeManager,
    LlamaRuntimeError,
    RUNTIME_ASSETS,
    RUNTIME_RELEASE,
    _safe_archive_path,
    _validate_server_binary,
)


class LlamaRuntimePathAndModelTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workspace-llama-runtime-")
        self.addCleanup(self.temp.cleanup)
        self.manager = LlamaCppRuntimeManager(self.temp.name)

    def test_detect_existing_llama_server_on_path(self):
        executable = Path(self.temp.name) / ("llama-server.exe" if os.name == "nt" else "llama-server")
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        executable.write_bytes(signature + bytes(64))
        with patch("llama_runtime.shutil.which", return_value=str(executable)):
            detected = self.manager.detect_existing_binary()
            detected_via_property = self.manager.binary_path
            runtime_status = self.manager.status()
        self.assertEqual(detected, executable.resolve())
        self.assertEqual(detected_via_property, executable.resolve())
        self.assertEqual(runtime_status["runtime_source"], "existing")

    def test_bundled_runtime_is_preferred_to_an_external_path_binary(self):
        bundle = Path(self.temp.name) / "resources" / "llama.cpp"
        bundle.mkdir(parents=True)
        filename = "llama-server.exe" if os.name == "nt" else "llama-server"
        signature = b"MZ" if os.name == "nt" else bytes((0x7F, 0x45, 0x4C, 0x46))
        bundled_binary = bundle / filename
        bundled_binary.write_bytes(signature + bytes(64))
        external_binary = Path(self.temp.name) / "external" / filename
        external_binary.parent.mkdir()
        external_binary.write_bytes(signature + bytes(64))

        with patch.dict(os.environ, {"WORKSPACE_BUNDLED_LLAMA_DIR": str(bundle)}):
            manager = LlamaCppRuntimeManager(Path(self.temp.name) / "bundled-data")
        with patch("llama_runtime.shutil.which", return_value=str(external_binary)):
            self.assertEqual(manager.binary_path, bundled_binary.resolve())
            status = manager.status()

        self.assertTrue(status["installed"])
        self.assertEqual(status["runtime_source"], "bundled")
        self.assertEqual(status["runtime_version"], RUNTIME_RELEASE)

    def test_huggingface_blob_url_is_normalized_and_other_hosts_are_rejected(self):
        from llama_runtime import normalize_huggingface_model_url
        self.assertEqual(
            normalize_huggingface_model_url(
                "https://huggingface.co/org/model/blob/main/model-Q4.gguf"
            ),
            "https://huggingface.co/org/model/resolve/main/model-Q4.gguf",
        )
        with self.assertRaisesRegex(LlamaRuntimeError, "Hugging Face"):
            normalize_huggingface_model_url("https://example.com/model.gguf")

    def test_model_directory_selection_persists_and_lists_existing_gguf_files(self):
        selected = Path(self.temp.name) / "lmstudio-models"
        selected.mkdir()
        (selected / "existing-Q4_K_M.gguf").write_bytes(b"GGUF" + (b"\x00" * 128))

        result = self.manager.set_models_directory(selected)

        self.assertEqual(Path(result["models_directory"]), selected.resolve())
        self.assertGreaterEqual(result["free_bytes"], 0)
        self.assertEqual(
            [model["id"] for model in self.manager.list_models()],
            ["existing-Q4_K_M.gguf"],
        )

        restored = LlamaCppRuntimeManager(self.temp.name)
        self.assertEqual(restored.models_directory, selected.resolve())
        self.assertEqual(
            [model["id"] for model in restored.list_models()],
            ["existing-Q4_K_M.gguf"],
        )

    def test_download_model_stores_valid_gguf(self):
        payload = b"GGUF" + (b"\\x00" * 128)

        class Response:
            status_code = 200
            headers = {"content-length": str(len(payload))}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def raise_for_status(self): return None
            def iter_bytes(self, chunk_size): yield payload

        class Client:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def stream(self, method, url): return Response()

        self.manager.http_client_factory = Client
        model = self.manager.download_model(
            "https://huggingface.co/org/model/resolve/main/Qwen-test-Q4_K_M.gguf"
        )
        self.assertEqual(model["id"], "Qwen-test-Q4_K_M.gguf")
        self.assertEqual(
            (self.manager.models_directory / model["id"]).read_bytes(),
            payload,
        )

    def test_download_model_rejects_non_gguf_payload(self):
        class Response:
            status_code = 200
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def raise_for_status(self): return None
            def iter_bytes(self, chunk_size): yield b"not-a-gguf-model"

        class Client:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def stream(self, method, url): return Response()

        self.manager.http_client_factory = Client
        with self.assertRaisesRegex(LlamaRuntimeError, "GGUF"):
            self.manager.download_model(
                "https://huggingface.co/org/model/resolve/main/model.gguf"
            )

    def test_archive_path_rejects_traversal_and_absolute_names(self):
        root = Path(self.temp.name) / "extract"
        root.mkdir()
        for name in ("../escape.exe", "/absolute.exe", "folder/../../escape.exe"):
            with self.subTest(name=name), self.assertRaises(LlamaRuntimeError):
                _safe_archive_path(root, name)

    def test_tar_extractor_accepts_only_internal_relative_symlinks(self):
        archive_path = Path(self.temp.name) / "internal-links.tar.gz"
        root = Path(self.temp.name) / "safe-extract"
        payload = b"binary payload"
        with tarfile.open(archive_path, "w:gz") as archive:
            binary = tarfile.TarInfo("runtime/lib/libggml.so.0")
            binary.size = len(payload)
            archive.addfile(binary, io.BytesIO(payload))
            link = tarfile.TarInfo("runtime/lib/libggml.so")
            link.type = tarfile.SYMTYPE
            link.linkname = "libggml.so.0"
            archive.addfile(link)
        root.mkdir()
        from llama_runtime import _safe_extract_tar
        _safe_extract_tar(archive_path, root)
        linked = root / "runtime" / "lib" / "libggml.so"
        self.assertTrue(linked.is_symlink())
        self.assertEqual(linked.read_bytes(), payload)

    def test_tar_extractor_rejects_symlinks_that_escape_the_runtime_root(self):
        archive_path = Path(self.temp.name) / "escaping-link.tar.gz"
        root = Path(self.temp.name) / "unsafe-extract"
        with tarfile.open(archive_path, "w:gz") as archive:
            link = tarfile.TarInfo("runtime/bin/llama-server")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../../../outside"
            archive.addfile(link)
        root.mkdir()
        from llama_runtime import _safe_extract_tar
        with self.assertRaisesRegex(LlamaRuntimeError, "unsafe symbolic link"):
            _safe_extract_tar(archive_path, root)

    def test_model_import_requires_gguf_header(self):
        with self.assertRaisesRegex(LlamaRuntimeError, "GGUF header"):
            self.manager.import_model(io.BytesIO(b"not a model file"), "test.gguf")

    def test_model_import_copies_to_workspace_storage_and_lists_metadata(self):
        payload = b"GGUF" + (b"\x00" * 200)
        model = self.manager.import_model(io.BytesIO(payload), "Qwen-test-Q4_K_M.gguf")

        self.assertEqual(model["id"], "Qwen-test-Q4_K_M.gguf")
        self.assertEqual(model["size_bytes"], len(payload))
        self.assertEqual(model["quantization"], "Q4_K_M")
        self.assertFalse(model["is_loaded"])
        self.assertEqual(
            [item["id"] for item in self.manager.list_models()],
            ["Qwen-test-Q4_K_M.gguf"],
        )
        self.assertEqual(
            (self.manager.models_directory / model["id"]).read_bytes(),
            payload,
        )

    def test_model_import_avoids_overwriting_an_existing_file(self):
        payload = b"GGUF" + (b"\x01" * 128)
        first = self.manager.import_model(io.BytesIO(payload), "same.gguf")
        second = self.manager.import_model(io.BytesIO(payload), "same.gguf")

        self.assertNotEqual(first["id"], second["id"])
        self.assertTrue((self.manager.models_directory / first["id"]).is_file())
        self.assertTrue((self.manager.models_directory / second["id"]).is_file())

    def test_nested_model_directory_selection_recursively_lists_and_resolves_gguf_files(self):
        selected = Path(self.temp.name) / "lmstudio-models"
        nested = selected / "publisher" / "Qwen-Model"
        nested.mkdir(parents=True)
        root_model = selected / "root-Q4_K_M.gguf"
        nested_model = nested / "nested-Q5_K_M.gguf"
        root_model.write_bytes(b"GGUF" + (b"\\x00" * 128))
        nested_model.write_bytes(b"GGUF" + (b"\\x01" * 128))

        self.manager.set_models_directory(selected)

        models = {item["id"]: item for item in self.manager.list_models()}
        self.assertEqual(set(models), {
            "root-Q4_K_M.gguf",
            "publisher/Qwen-Model/nested-Q5_K_M.gguf",
        })
        self.assertEqual(
            self.manager.resolve_model("publisher/Qwen-Model/nested-Q5_K_M.gguf"),
            nested_model.resolve(),
        )
        self.assertEqual(
            models["publisher/Qwen-Model/nested-Q5_K_M.gguf"]["name"],
            "Nested Q5_K_M",
        )

    def test_friendly_model_names_preserve_decimal_versions_and_model_family(self):
        self.assertEqual(
            self.manager._friendly_model_name("Qwen3.5-4B-Q4_K_M.gguf"),
            "Qwen 3.5 4B Q4_K_M",
        )
        self.assertEqual(
            self.manager._friendly_model_name("Qwen2.5-Coder-14B-Instruct-Q4_K_M.gguf"),
            "Qwen 2.5 Coder 14B Instruct Q4_K_M",
        )

    def test_model_inventory_keeps_duplicate_copies_as_independent_models(self):
        selected = Path(self.temp.name) / "lmstudio-models"
        canonical = selected / "lmstudio-community" / "Qwen3.5-4B-GGUF" / "Qwen3.5-4B-Q4_K_M.gguf"
        canonical.parent.mkdir(parents=True)
        payload = b"GGUF" + bytes(1024)
        canonical.write_bytes(payload)
        (selected / "qwen 3.5-4b.gguf").write_bytes(payload)
        projector = selected / "lmstudio-community" / "Qwen3.5-4B-GGUF" / "mmproj-Qwen3.5-4B-BF16.gguf"
        projector.write_bytes(b"GGUF" + bytes(256))
        self.manager.set_models_directory(selected)

        models = self.manager.list_models()
        models_by_id = {model["id"]: model for model in models}

        self.assertEqual(len(models), 2)
        self.assertEqual(
            set(models_by_id),
            {
                "lmstudio-community/Qwen3.5-4B-GGUF/Qwen3.5-4B-Q4_K_M.gguf",
                "qwen 3.5-4b.gguf",
            },
        )
        self.assertEqual(
            models_by_id["lmstudio-community/Qwen3.5-4B-GGUF/Qwen3.5-4B-Q4_K_M.gguf"]["name"],
            "Qwen 3.5 4B Q4_K_M",
        )
        self.assertTrue(all("duplicate_count" not in model for model in models))

        self.manager.rename_model("qwen 3.5-4b.gguf", "Renamed 4B copy")
        renamed = {model["id"]: model for model in self.manager.list_models()}
        self.assertEqual(len(renamed), 2)
        self.assertEqual(renamed["qwen 3.5-4b.gguf"]["name"], "Renamed 4B copy")

    def test_health_check_accepts_llama_server_ready_without_comparing_storage_id_to_api_alias(self):
        self.manager._base_url = "http://127.0.0.1:12345"
        self.manager._model_id = "publisher/nested-model.gguf"

        class Response:
            status_code = 200
            def __init__(self, payload=None):
                self.payload = payload
            def json(self):
                return self.payload

        with patch("llama_runtime.httpx.get", side_effect=[
            Response(),
            Response({"data": [{"id": "nested-model.gguf"}]}),
        ]) as request:
            self.assertTrue(self.manager._probe_health())
        self.assertEqual(request.call_count, 2)
        request.assert_any_call("http://127.0.0.1:12345/health", timeout=1.5, trust_env=False)
        request.assert_any_call("http://127.0.0.1:12345/v1/models", timeout=1.5, trust_env=False)

    def test_startup_can_be_cancelled_without_taking_the_startup_lock(self):
        event = threading.Event()
        self.manager._startup_cancel_event = event

        result = self.manager.cancel_startup()

        self.assertTrue(result["cancelling"])
        self.assertTrue(event.is_set())

    def test_model_id_cannot_escape_managed_model_directory(self):
        nested = Path(self.temp.name) / "models" / "folder"
        nested.mkdir(parents=True)
        (nested / "model.gguf").write_bytes(b"GGUF" + (b"\\x00" * 128))
        self.manager.set_models_directory(nested.parent)
        outside = Path(self.temp.name) / "outside.gguf"
        outside.write_bytes(b"GGUF" + (b"\\x00" * 128))
        for model_id in (
            "../outside.gguf",
            "folder/../outside.gguf",
            "folder\\\\model.gguf",
            str(outside),
            "folder/model.txt",
        ):
            with self.subTest(model_id=model_id), self.assertRaises(LlamaRuntimeError):
                self.manager.resolve_model(model_id)

    def test_hiding_model_preserves_file_and_restore_makes_it_visible(self):
        payload = b"GGUF" + (b"\\x03" * 128)
        model = self.manager.import_model(io.BytesIO(payload), "keep-me.gguf")
        path = self.manager.resolve_model(model["id"])

        self.manager.remove_model(model["id"])

        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), payload)
        self.assertNotIn(model["id"], [item["id"] for item in self.manager.list_models()])
        self.assertIn(model["id"], [item["id"] for item in self.manager.list_hidden_models()])

        self.manager.restore_model(model["id"])

        self.assertTrue(path.is_file())
        self.assertIn(model["id"], [item["id"] for item in self.manager.list_models()])
        self.assertEqual(self.manager.list_hidden_models(), [])

    def test_explicit_model_file_deletion_removes_file(self):
        model = self.manager.import_model(io.BytesIO(b"GGUF" + (b"\\x04" * 128)), "delete-me.gguf")
        path = self.manager.resolve_model(model["id"])

        self.manager.delete_model_file(model["id"])

        self.assertFalse(path.exists())
        self.assertNotIn(model["id"], [item["id"] for item in self.manager.list_models()])

    def test_removing_active_model_is_rejected(self):
        payload = b"GGUF" + (b"\x02" * 128)
        model = self.manager.import_model(io.BytesIO(payload), "active.gguf")
        self.manager._model_id = model["id"]
        self.manager._base_url = "http://127.0.0.1:9931"
        self.manager._process = object()
        self.manager._process_is_psutil = False
        with patch.object(self.manager, "_is_process_running", return_value=True):
            with self.assertRaisesRegex(LlamaRuntimeError, "Unload"):
                self.manager.remove_model(model["id"])

    def test_launch_arguments_are_explicit_and_loopback_only(self):
        args = self.manager.build_launch_arguments(
            "C:/Workspace/llama-server.exe",
            "C:/Workspace/models/test.gguf",
            23456,
            context_length=8192,
            threads=4,
        )
        self.assertEqual(args, [
            "C:/Workspace/llama-server.exe",
            "--model", "C:/Workspace/models/test.gguf",
            "--host", "127.0.0.1",
            "--port", "23456",
            "--ctx-size", "8192",
            "--threads", "4",
            "--n-gpu-layers", "0",
            "--alias", "test.gguf",
            "--parallel", "1",
            "--batch-size", "512",
            "--ubatch-size", "128",
            "--cache-type-k", "q8_0",
            "--cache-type-v", "q8_0",
            "--jinja",
        ])

    def test_large_models_receive_a_size_based_startup_timeout(self):
        gib = 1024 ** 3
        self.assertEqual(
            self.manager._startup_timeout_for_size(2 * gib, 240.0),
            360.0,
        )
        self.assertEqual(
            self.manager._startup_timeout_for_size(9 * gib, 240.0),
            990.0,
        )
        self.assertEqual(
            self.manager._startup_timeout_for_size(40 * gib, 240.0),
            1200.0,
        )

    def test_default_threads_prefer_physical_cores(self):
        with patch("llama_runtime.psutil.cpu_count", return_value=4):
            self.assertEqual(self.manager._default_cpu_threads(), 4)

    def test_launch_arguments_force_cpu_only(self):
        args = self.manager.build_launch_arguments(
            "C:/Workspace/llama-server.exe",
            "C:/Workspace/models/test.gguf",
            23456,
            context_length=8192,
            threads=4,
        )
        self.assertEqual(args[args.index("--n-gpu-layers") + 1], "0")

    def test_reasoning_budget_is_passed_to_llama_server_when_configured(self):
        args = self.manager.build_launch_arguments(
            "C:/Workspace/llama-server.exe",
            "C:/Workspace/models/test.gguf",
            23456,
            context_length=8192,
            threads=4,
            reasoning_budget=768,
        )
        self.assertEqual(args[-2:], ["--reasoning-budget", "768"])
        self.assertLess(args.index("--reasoning-budget"), len(args))

    def test_reasoning_budget_accepts_unlimited_and_rejects_out_of_range_values(self):
        args = self.manager.build_launch_arguments(
            "llama-server", "model.gguf", 12345,
            context_length=4096, threads=4, reasoning_budget=-1,
        )
        self.assertNotIn("--reasoning-budget", args)
        for budget in (-2, 32769):
            with self.subTest(budget=budget), self.assertRaisesRegex(
                LlamaRuntimeError, "Reasoning token budget"
            ):
                self.manager.start_model("model.gguf", reasoning_budget=budget)

    def test_windows_pe_and_linux_elf_binary_signatures_are_recognized(self):
        with tempfile.TemporaryDirectory(prefix="workspace-runtime-signature-") as folder:
            root = Path(folder)
            windows_binary = root / "llama-server.exe"
            windows_binary.write_bytes(b"MZ" + bytes(64))
            linux_binary = root / "llama-server"
            linux_binary.write_bytes(bytes((0x7F, 0x45, 0x4C, 0x46)) + bytes(64))

            _validate_server_binary(windows_binary, system="Windows")
            _validate_server_binary(linux_binary, system="Linux")

    def test_binary_signature_validation_rejects_invalid_header(self):
        with tempfile.TemporaryDirectory(prefix="workspace-runtime-signature-") as folder:
            invalid_binary = Path(folder) / "not-a-server"
            invalid_binary.write_bytes(b"not executable")
            with self.assertRaisesRegex(LlamaRuntimeError, "file signature"):
                _validate_server_binary(invalid_binary, system="Linux")
            with self.assertRaisesRegex(LlamaRuntimeError, "file signature"):
                _validate_server_binary(invalid_binary, system="Windows")

    def test_server_binary_search_skips_a_non_binary_launcher_with_the_same_name(self):
        root = Path(self.temp.name) / "candidate-root"
        wrapper = root / "llama-server"
        real_binary = root / "runtime" / "llama-server"
        real_binary.parent.mkdir(parents=True)
        root.mkdir(exist_ok=True)
        wrapper.write_text("#!/bin/sh" + chr(10) + "echo wrapper" + chr(10), encoding="utf-8")
        real_binary.write_bytes(bytes((0x7F, 0x45, 0x4C, 0x46)) + bytes(128))

        from llama_runtime import _find_server_binary
        selected = _find_server_binary(root, "llama-server", system="Linux")
        self.assertEqual(selected, real_binary.resolve())

    def test_server_binary_search_reports_candidate_headers_when_none_are_valid(self):
        root = Path(self.temp.name) / "invalid-candidates"
        root.mkdir()
        candidate = root / "llama-server"
        candidate.write_bytes(b"#!/b" + bytes(32))
        from llama_runtime import _find_server_binary
        with self.assertRaisesRegex(LlamaRuntimeError, "header=23212f62"):
            _find_server_binary(root, "llama-server", system="Linux")

    def test_known_runtime_assets_are_pinned_and_have_integrity_metadata(self):
        self.assertIn(("Windows", "x86_64"), RUNTIME_ASSETS)
        self.assertIn(("Linux", "x86_64"), RUNTIME_ASSETS)
        for asset in RUNTIME_ASSETS.values():
            self.assertEqual(len(asset["sha256"]), 64)
            self.assertGreater(asset["size"], 1_000_000)
            self.assertIn(RUNTIME_RELEASE, asset["url"])


    def test_model_display_name_is_persisted_resettable_and_scoped_to_folder(self):
        first_folder = Path(self.temp.name) / "models-one"
        (first_folder / "qwen").mkdir(parents=True)
        (first_folder / "qwen" / "model-Q4_K_M.gguf").write_bytes(b"GGUF" + bytes(128))
        self.manager.set_models_directory(first_folder)

        renamed = self.manager.rename_model("qwen/model-Q4_K_M.gguf", "Fast Qwen")
        self.assertEqual(renamed["name"], "Fast Qwen")
        model = self.manager.list_models()[0]
        self.assertEqual(model["name"], "Fast Qwen")
        self.assertTrue(model["is_renamed"])
        self.assertEqual(model["path"], "qwen/model-Q4_K_M.gguf")

        restored = LlamaCppRuntimeManager(self.temp.name)
        self.assertEqual(restored.list_models()[0]["name"], "Fast Qwen")

        second_folder = Path(self.temp.name) / "models-two"
        (second_folder / "qwen").mkdir(parents=True)
        (second_folder / "qwen" / "model-Q4_K_M.gguf").write_bytes(b"GGUF" + bytes(128))
        restored.set_models_directory(second_folder)
        self.assertEqual(restored.list_models()[0]["name"], "Model Q4_K_M")

        restored.rename_model("qwen/model-Q4_K_M.gguf", "")
        self.assertFalse(restored.list_models()[0]["is_renamed"])
        self.assertEqual(restored.list_models()[0]["name"], "Model Q4_K_M")


class LlamaRuntimeOwnershipTests(unittest.TestCase):
    def test_status_does_not_claim_an_unrelated_external_runtime(self):
        with tempfile.TemporaryDirectory(prefix="workspace-llama-owner-") as folder:
            manager = LlamaCppRuntimeManager(folder)
            # This test is about Workspace ownership, not whether the developer
            # machine happens to have a separate llama-server on PATH.
            with patch.object(manager, "detect_existing_binary", return_value=None):
                status = manager.status()
            self.assertFalse(status["installed"])
            self.assertFalse(status["running"])
            self.assertFalse(status["managed_by_workspace"])
            self.assertIsNone(status["base_url"])

    def test_loading_requires_installed_runtime_and_managed_model(self):
        with tempfile.TemporaryDirectory(prefix="workspace-llama-owner-") as folder:
            manager = LlamaCppRuntimeManager(folder)
            model = manager.import_model(io.BytesIO(b"GGUF" + (b"\x00" * 128)), "model.gguf")
            # Keep the test independent of any locally installed llama.cpp.
            with patch.object(manager, "detect_existing_binary", return_value=None):
                with self.assertRaisesRegex(LlamaRuntimeError, "not installed"):
                    manager.start_model(model["id"])

if __name__ == "__main__":
    unittest.main()
