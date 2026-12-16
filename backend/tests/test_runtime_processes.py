import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from runtime_processes import (
    LMStudioRuntimeController,
    RuntimeControlError,
    _resolve_lms_cli,
)


class RuntimeCliResolutionTests(unittest.TestCase):
    def test_resolves_cli_from_platform_specific_home_path(self):
        with tempfile.TemporaryDirectory(prefix="runtime-cli-") as folder:
            binary = Path(folder) / ".lmstudio" / "bin" / "lms.exe"
            binary.parent.mkdir(parents=True)
            binary.write_text("fixture", encoding="utf-8")

            result = _resolve_lms_cli(
                environ={},
                home=folder,
                system="win32",
                which=lambda _name: None,
            )

        self.assertEqual(result, binary.resolve())

    def test_explicit_cli_path_takes_precedence(self):
        with tempfile.TemporaryDirectory(prefix="runtime-cli-") as folder:
            binary = Path(folder) / "custom-lms"
            binary.write_text("fixture", encoding="utf-8")
            result = _resolve_lms_cli(
                environ={"LMSTUDIO_CLI_PATH": str(binary)},
                home=folder,
                system="linux",
                which=lambda _name: None,
            )

        self.assertEqual(result, binary.resolve())

    def test_missing_explicit_cli_path_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="runtime-cli-") as folder:
            result = _resolve_lms_cli(
                environ={"LMSTUDIO_CLI_PATH": str(Path(folder) / "missing")},
                home=folder,
                which=lambda _name: None,
            )

        self.assertIsNone(result)


class LMStudioRuntimeControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="workspace-lms-controller-")
        self.addCleanup(self.temp_dir.cleanup)
        self.cli = Path(self.temp_dir.name) / ("lms.exe")
        self.cli.write_text("fixture", encoding="utf-8")
        self.commands = []
        self.running = False

    def runner(self, args, **kwargs):
        self.commands.append((args, kwargs))
        if args[1:3] == ["daemon", "status"]:
            payload = {"status": "running" if self.daemon_running else "not-running"}
            return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")
        if args[1:3] == ["daemon", "up"]:
            self.daemon_running = True
            return subprocess.CompletedProcess(args, 0, '{"status":"running","pid":10}', "")
        if args[1:3] == ["daemon", "down"]:
            self.daemon_running = False
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1:3] == ["server", "start"]:
            self.running = True
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1:3] == ["server", "stop"]:
            self.running = False
            return subprocess.CompletedProcess(args, 0, "", "")
        return subprocess.CompletedProcess(args, 1, "", "unexpected command")

    def controller(self, *, mode="desktop", probe=None):
        return LMStudioRuntimeController(
            "http://127.0.0.1:1234",
            mode=mode,
            cli_path=self.cli,
            runner=self.runner,
            port_probe=probe or (lambda _host, _port, _timeout: self.running),
            sleep=lambda _seconds: None,
            monotonic=lambda: 0.0,
        )

    def test_status_reports_an_existing_server_without_claiming_ownership(self):
        self.running = True
        controller = self.controller()

        status = controller.status()

        self.assertTrue(status.running)
        self.assertFalse(status.managed_by_workspace)
        self.assertFalse(status.can_stop)
        self.assertEqual(self.commands, [])

    def test_start_launches_only_loopback_server_and_stop_only_when_owned(self):
        controller = self.controller()

        started = controller.start()
        self.assertTrue(started.running)
        self.assertTrue(started.managed_by_workspace)
        self.assertTrue(started.can_stop)
        self.assertEqual(self.commands[0][0], [
            str(self.cli.resolve()),
            "server", "start", "--port", "1234", "--bind", "127.0.0.1",
        ])
        self.assertFalse(self.commands[0][1]["shell"])

        stopped = controller.stop()
        self.assertFalse(stopped.running)
        self.assertFalse(stopped.managed_by_workspace)
        self.assertEqual(self.commands[-1][0], [str(self.cli.resolve()), "server", "stop"])

    def test_concurrent_start_requests_launch_only_one_server(self):
        start_entered = threading.Event()
        release_start = threading.Event()
        second_attempting = threading.Event()
        errors = []
        results = []

        def delayed_runner(args, **kwargs):
            if args[1:3] == ["server", "start"]:
                start_entered.set()
                if not release_start.wait(timeout=3):
                    raise RuntimeError("Timed out waiting to release the test start command.")
            return self.runner(args, **kwargs)

        controller = LMStudioRuntimeController(
            "http://127.0.0.1:1234",
            cli_path=self.cli,
            runner=delayed_runner,
            port_probe=lambda _host, _port, _timeout: self.running,
            sleep=lambda _seconds: None,
            monotonic=lambda: 0.0,
        )

        def invoke_start(*, second=False):
            try:
                if second:
                    second_attempting.set()
                results.append(controller.start())
            except Exception as error:
                errors.append(error)

        first = threading.Thread(target=invoke_start)
        second = threading.Thread(target=lambda: invoke_start(second=True))
        first.start()
        self.assertTrue(start_entered.wait(timeout=2))
        second.start()
        self.assertTrue(second_attempting.wait(timeout=2))
        time.sleep(0.05)
        release_start.set()
        first.join(timeout=3)
        second.join(timeout=3)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        server_starts = [
            command for command, _kwargs in self.commands
            if command[1:3] == ["server", "start"]
        ]
        self.assertEqual(len(server_starts), 1)

    def test_start_does_not_take_ownership_of_an_existing_server(self):
        self.running = True
        controller = self.controller()

        status = controller.start()

        self.assertTrue(status.running)
        self.assertFalse(status.managed_by_workspace)
        self.assertEqual(self.commands, [])

    def test_stop_refuses_to_stop_a_server_owned_by_another_application(self):
        self.running = True
        controller = self.controller()

        with self.assertRaisesRegex(RuntimeControlError, "will not stop"):
            controller.stop()

        self.assertEqual(self.commands, [])

    def test_headless_mode_starts_and_stops_only_its_own_daemon(self):
        self.daemon_running = False
        controller = self.controller(mode="llmster")

        started = controller.start()
        self.assertTrue(started.running)
        self.assertTrue(started.managed_by_workspace)
        self.assertTrue(started.daemon_running)
        self.assertEqual(
            [entry[0][1:3] for entry in self.commands],
            [
                ["daemon", "status"],
                ["daemon", "up"],
                ["server", "start"],
                ["daemon", "status"],
            ],
        )

        stopped = controller.stop()
        self.assertFalse(stopped.running)
        self.assertFalse(stopped.daemon_running)
        self.assertEqual(
            [entry[0][1:3] for entry in self.commands[-4:]],
            [
                ["daemon", "status"],
                ["server", "stop"],
                ["daemon", "down"],
                ["daemon", "status"],
            ],
        )

    def test_headless_mode_leaves_an_existing_daemon_running(self):
        self.daemon_running = True
        controller = self.controller(mode="llmster")

        controller.start()
        controller.stop()

        daemon_commands = [entry[0][1:3] for entry in self.commands if entry[0][1] == "daemon"]
        self.assertEqual(daemon_commands, [
            ["daemon", "status"],
            ["daemon", "status"],
            ["daemon", "status"],
            ["daemon", "status"],
        ])
        self.assertTrue(self.daemon_running)

    def test_non_loopback_runtime_url_cannot_be_managed(self):
        controller = LMStudioRuntimeController(
            "http://192.168.1.5:1234",
            cli_path=self.cli,
            runner=self.runner,
            port_probe=lambda *_args: False,
        )

        status = controller.status()
        self.assertFalse(status.control_available)
        self.assertFalse(status.can_start)
        with self.assertRaisesRegex(RuntimeControlError, "loopback"):
            controller.start()

    def test_cli_failure_is_reported_without_exposing_command_output(self):
        def failure(args, **kwargs):
            return subprocess.CompletedProcess(args, 2, "", "private diagnostic output")

        controller = LMStudioRuntimeController(
            "http://127.0.0.1:1234",
            cli_path=self.cli,
            runner=failure,
            port_probe=lambda *_args: False,
        )

        with self.assertRaisesRegex(RuntimeControlError, "exit code 2") as raised:
            controller.start()
        self.assertNotIn("private diagnostic output", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
