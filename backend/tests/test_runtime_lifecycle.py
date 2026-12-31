import sys
import threading
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from runtime_lifecycle import RuntimeBusyError, RuntimeLifecycleCoordinator


class FakeManager:
    def __init__(self, *, provider="llama.cpp"):
        self.provider = provider
        self.status_calls = 0
        self.progress_state = {"active": False, "stage": "idle", "message": "idle"}
        self.started = threading.Event()
        self.release = threading.Event()
        self.cancelled = False
        self.fail = None

    def status(self):
        self.status_calls += 1
        return {
            "provider": self.provider,
            "installed": True,
            "running": False,
            "ready": False,
            "active_model": None,
            "message": None,
        }

    def load_progress(self):
        return dict(self.progress_state)

    def start_model(self, model_id, **options):
        self.progress_state = {
            "active": True,
            "stage": "starting_engine",
            "message": "Starting test model…",
            "elapsed_seconds": 0.1,
        }
        self.started.set()
        self.release.wait(2)
        if self.cancelled:
            self.progress_state = {"active": False, "stage": "cancelled", "message": "Cancelled."}
            raise RuntimeError("Model loading was cancelled.")
        if self.fail:
            self.progress_state = {"active": False, "stage": "failed", "message": self.fail}
            raise RuntimeError(self.fail)
        self.progress_state = {
            "active": False,
            "stage": "ready",
            "message": "Model is ready.",
            "load_time_seconds": 0.4,
        }
        return {"model_id": model_id, "load_time_seconds": 0.4, "load_config": options}

    def cancel_startup(self):
        self.cancelled = True
        self.release.set()
        return {"cancelling": True, "message": "Stopping llama.cpp startup."}

    def cancel_load(self):
        self.cancelled = True
        self.release.set()
        return {"cancelling": True, "message": "Stopping custom engine startup."}


class RuntimeLifecycleCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.native = FakeManager(provider="Custom inference engine")
        self.llama = FakeManager(provider="llama.cpp")
        self.coordinator = RuntimeLifecycleCoordinator(self.native, self.llama)

    def _run_load(self, errors, provider):
        try:
            self.coordinator.start_model(provider, "test.gguf", context_length=4096)
        except Exception as error:
            errors.append(str(error))

    def test_active_status_is_nonblocking_and_does_not_reenter_manager_status(self):
        errors = []
        worker = threading.Thread(target=lambda: self._run_load(errors, "llama_cpp"), daemon=True)
        worker.start()
        self.assertTrue(self.llama.started.wait(1))
        calls_before = self.llama.status_calls

        status = self.coordinator.status("llama_cpp")
        progress = self.coordinator.progress("llama_cpp")

        self.assertTrue(status["loading"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["load_operation"]["phase"], "starting_engine")
        self.assertTrue(progress["active"])
        self.assertEqual(self.llama.status_calls, calls_before)
        self.assertEqual(calls_before, 1)

        self.llama.release.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertFalse(self.coordinator.status("llama_cpp")["loading"])

    def test_second_load_is_rejected_while_one_is_active(self):
        errors = []
        worker = threading.Thread(target=lambda: self._run_load(errors, "llama_cpp"), daemon=True)
        worker.start()
        self.assertTrue(self.llama.started.wait(1))
        with self.assertRaises(RuntimeBusyError):
            self.coordinator.start_model("native_inference", "another.gguf")
        self.llama.release.set()
        worker.join(1)
        self.assertEqual(errors, [])

    def test_cancel_is_routed_to_the_active_provider(self):
        errors = []
        worker = threading.Thread(target=lambda: self._run_load(errors, "native_inference"), daemon=True)
        worker.start()
        self.assertTrue(self.native.started.wait(1))
        result = self.coordinator.cancel("native_inference")
        worker.join(1)
        self.assertTrue(result["cancelling"])
        self.assertTrue(self.native.cancelled)
        self.assertEqual(len(errors), 1)
        self.assertIn("cancelled", errors[0].casefold())
        self.assertEqual(self.coordinator.progress("native_inference")["operation"]["phase"], "cancelled")

    def test_unknown_provider_is_rejected_instead_of_routed_to_llama(self):
        with self.assertRaisesRegex(ValueError, "Unsupported inference runtime provider"):
            self.coordinator.status("not-a-provider")
        self.assertEqual(self.native.status_calls, 0)
        self.assertEqual(self.llama.status_calls, 0)

    def test_load_failures_are_preserved_in_nonblocking_progress(self):
        self.llama.fail = "model file failed validation"
        self.llama.release.set()
        with self.assertRaisesRegex(RuntimeError, "failed validation"):
            self.coordinator.start_model("llama_cpp", "bad.gguf")
        progress = self.coordinator.progress("llama_cpp")
        self.assertEqual(progress["operation"]["phase"], "failed")
        self.assertIn("failed validation", progress["operation"]["message"])


if __name__ == "__main__":
    unittest.main()
