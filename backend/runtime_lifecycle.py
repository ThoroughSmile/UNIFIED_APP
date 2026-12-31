"""Single-flight lifecycle controller for Workspace-managed model operations.

Inference managers still own processes, package verification and model details.
This layer owns operation admission, cancellation routing and nonblocking state.
"""
from __future__ import annotations

import threading
import time
import uuid
from copy import deepcopy
from typing import Any, Callable


class RuntimeBusyError(RuntimeError):
    """Raised when an operation overlaps an active model load."""


class RuntimeLifecycleCoordinator:
    """Serialize model operations and serve lifecycle snapshots during startup."""

    def __init__(self, native_manager: Any, llama_manager: Any, *, clock=time.monotonic):
        self._native = native_manager
        self._llama = llama_manager
        self._clock = clock
        self._lock = threading.RLock()
        self._active: dict[str, Any] | None = None
        self._last_operation: dict[str, Any] = {
            "active": False,
            "phase": "idle",
            "message": "No model load is active.",
        }

    @staticmethod
    def _provider_key(provider: str) -> str:
        if provider not in {"native_inference", "llama_cpp"}:
            raise ValueError(f"Unsupported inference runtime provider: {provider!r}")
        return provider

    def _manager(self, provider: str) -> Any:
        return self._native if self._provider_key(provider) == "native_inference" else self._llama

    def is_loading(self) -> bool:
        with self._lock:
            return self._active is not None

    def active_provider(self) -> str | None:
        with self._lock:
            return self._active.get("provider") if self._active else None

    def _reserve_load_locked(self, provider_key: str, model_id: str) -> tuple[str, float]:
        if self._active is not None:
            raise RuntimeBusyError(
                f"Model load {self._active.get('model_id')!r} is already active. "
                "Cancel it or let it finish before starting another load."
            )
        started_at = self._clock()
        operation_id = uuid.uuid4().hex
        self._active = {
            "operation_id": operation_id,
            "provider": provider_key,
            "model_id": model_id,
            "phase": "preparing",
            "message": "Preparing model load…",
            "started_at": started_at,
            "baseline": {},
        }
        self._last_operation = {
            "active": True,
            "operation_id": operation_id,
            "provider": provider_key,
            "model_id": model_id,
            "phase": "preparing",
            "message": "Preparing model load…",
            "elapsed_seconds": 0.0,
        }
        return operation_id, started_at

    def _execute_reserved(
        self,
        provider_key: str,
        model_id: str,
        options: dict[str, Any],
        operation_id: str,
        started_at: float,
    ) -> dict[str, Any]:
        manager = self._manager(provider_key)
        try:
            # This manager status read happens only after the coordinator has
            # admitted the load. Further status polling never re-enters it.
            baseline = manager.status()
            with self._lock:
                if self._active and self._active.get("operation_id") == operation_id:
                    self._active["baseline"] = deepcopy(baseline)
                    self._active["phase"] = "starting"
                    self._active["message"] = "Starting inference engine…"

            result = manager.start_model(model_id, **options)
            completed_at = self._clock()
            with self._lock:
                self._last_operation = {
                    "active": False,
                    "operation_id": operation_id,
                    "provider": provider_key,
                    "model_id": model_id,
                    "phase": "ready",
                    "message": "Model is ready.",
                    "elapsed_seconds": round(max(0.0, completed_at - started_at), 3),
                    "load_time_seconds": result.get("load_time_seconds"),
                }
            return result
        except Exception as error:
            completed_at = self._clock()
            with self._lock:
                self._last_operation = {
                    "active": False,
                    "operation_id": operation_id,
                    "provider": provider_key,
                    "model_id": model_id,
                    "phase": "cancelled" if "cancel" in str(error).casefold() else "failed",
                    "message": str(error)[:1200],
                    "error": str(error)[:1200],
                    "elapsed_seconds": round(max(0.0, completed_at - started_at), 3),
                }
            raise
        finally:
            with self._lock:
                if self._active and self._active.get("operation_id") == operation_id:
                    self._active = None

    def start_model(self, provider: str, model_id: str, **options: Any) -> dict[str, Any]:
        """Start a load for a known provider."""
        provider_key = self._provider_key(provider)
        with self._lock:
            operation_id, started_at = self._reserve_load_locked(provider_key, model_id)
        return self._execute_reserved(provider_key, model_id, options, operation_id, started_at)

    def start_selected_model(
        self,
        provider_getter: Callable[[], str],
        model_id: str,
        **options: Any,
    ) -> dict[str, Any]:
        """Read the selected provider and reserve the load in one atomic step."""
        with self._lock:
            provider_key = self._provider_key(provider_getter())
            operation_id, started_at = self._reserve_load_locked(provider_key, model_id)
        return self._execute_reserved(provider_key, model_id, options, operation_id, started_at)

    def run_when_idle(self, operation: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a short provider-control operation atomically against load admission."""
        with self._lock:
            if self._active is not None:
                raise RuntimeBusyError(
                    "A model load is active. Cancel or wait for it before changing the inference runtime."
                )
            return operation(*args, **kwargs)

    def status(self, provider: str) -> dict[str, Any]:
        """Return a manager snapshot without entering its lock during a load."""
        provider_key = self._provider_key(provider)
        manager = self._manager(provider_key)
        with self._lock:
            active = (
                deepcopy(self._active)
                if self._active and self._active.get("provider") == provider_key
                else None
            )
        if active is None:
            result = manager.status()
            with self._lock:
                last = deepcopy(self._last_operation)
            result["load_operation"] = last
            result["loading"] = False
            return result

        baseline = active.get("baseline") if isinstance(active.get("baseline"), dict) else {}
        result = deepcopy(baseline)
        progress = manager.load_progress()
        progress_active = bool(progress.get("active"))
        result.update({
            "loading": True,
            "ready": False,
            "load_operation": {
                "active": True,
                "operation_id": active["operation_id"],
                "provider": provider_key,
                "model_id": active["model_id"],
                "phase": progress.get("stage") if progress_active else active["phase"],
                "message": progress.get("message") if progress_active else active["message"],
                "elapsed_seconds": progress.get(
                    "elapsed_seconds",
                    round(max(0.0, self._clock() - active["started_at"]), 1),
                ),
            },
            "load_progress": progress,
        })
        return result

    def progress(self, provider: str) -> dict[str, Any]:
        provider_key = self._provider_key(provider)
        manager = self._manager(provider_key)
        progress = manager.load_progress()
        with self._lock:
            active = (
                deepcopy(self._active)
                if self._active and self._active.get("provider") == provider_key
                else None
            )
            last = deepcopy(self._last_operation)
        if active is not None:
            progress_active = bool(progress.get("active"))
            return {
                **progress,
                "active": True,
                "operation_id": active["operation_id"],
                "model_id": active["model_id"],
                "provider": provider_key,
                "phase": progress.get("stage") if progress_active else active["phase"],
                "message": progress.get("message") if progress_active else active["message"],
                "elapsed_seconds": progress.get(
                    "elapsed_seconds",
                    round(max(0.0, self._clock() - active["started_at"]), 1),
                ),
            }
        return {**progress, "active": bool(progress.get("active", False)), "operation": last}

    def cancel(self, provider: str) -> dict[str, Any]:
        provider_key = self._provider_key(provider)
        with self._lock:
            active = (
                deepcopy(self._active)
                if self._active and self._active.get("provider") == provider_key
                else None
            )
        if active is None:
            return {"cancelling": False, "message": "No model load is currently active."}

        manager = self._manager(provider_key)
        result = manager.cancel_load() if provider_key == "native_inference" else manager.cancel_startup()
        with self._lock:
            if self._active and self._active.get("operation_id") == active["operation_id"]:
                self._active["phase"] = "cancelling"
                self._active["message"] = result.get("message", "Cancelling model load…")
        return result
