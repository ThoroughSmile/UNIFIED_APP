import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_processes import (
    MCPProcessError,
    MCPProcessSupervisor,
    ManagedMCPProcess,
    _ensure_node_dependencies,
    build_process_args,
    build_process_creation_flags,
)


class MCPProcessSupervisorTests(unittest.TestCase):
    def test_windows_mcp_children_do_not_create_visible_console_windows(self):
        flags = build_process_creation_flags(
            platform="nt",
            no_window_flag=0x08000000,
            new_group_flag=0x00000200,
        )
        self.assertEqual(flags, 0x08000200)
        self.assertEqual(
            build_process_creation_flags(
                platform="posix",
                no_window_flag=0x08000000,
                new_group_flag=0x00000200,
            ),
            0,
        )

    def test_windows_process_tree_cleanup_uses_hidden_console_flags(self):
        class FakeProcess:
            pid = 123

            @staticmethod
            def poll():
                return None

            @staticmethod
            def wait(timeout):
                return 0

        with (
            patch("mcp_processes.os.name", "nt"),
            patch("mcp_processes.subprocess.run") as run,
        ):
            ManagedMCPProcess._terminate_process_tree(FakeProcess(), 1.0)

        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["creationflags"], 0x08000200)

    def _node_project(self, *, lockfile=True, node_modules=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "package.json").write_text(
            '{"name":"fixture-mcp","dependencies":{"example":"1.0.0"}}',
            encoding="utf-8",
        )
        if lockfile:
            (root / "package-lock.json").write_text("{}", encoding="utf-8")
        if node_modules:
            (root / "node_modules").mkdir()
        return root

    def test_node_dependencies_use_npm_ci_when_lockfile_exists(self):
        root = self._node_project(lockfile=True)
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch("mcp_processes.shutil.which", return_value="npm"),
            patch("mcp_processes.subprocess.run", return_value=completed) as run,
        ):
            _ensure_node_dependencies("node", str(root))

        args = run.call_args.args[0]
        command = args if isinstance(args, str) else " ".join(args)
        self.assertIn("ci", command)
        self.assertNotIn("install", command)
        self.assertEqual(run.call_args.kwargs["cwd"], str(root))
        self.assertEqual(run.call_args.kwargs["timeout"], 300)

    def test_node_dependencies_use_npm_install_without_lockfile(self):
        root = self._node_project(lockfile=False)
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")
        with (
            patch("mcp_processes.shutil.which", return_value="npm"),
            patch("mcp_processes.subprocess.run", return_value=completed) as run,
        ):
            _ensure_node_dependencies("node.exe", str(root))

        args = run.call_args.args[0]
        command = args if isinstance(args, str) else " ".join(args)
        self.assertIn("install", command)
        self.assertNotIn(" ci ", f" {command} ")

    def test_node_dependencies_are_skipped_when_modules_exist(self):
        root = self._node_project(node_modules=True)
        with patch("mcp_processes.subprocess.run") as run:
            _ensure_node_dependencies("node", str(root))
        run.assert_not_called()

    def test_non_node_servers_do_not_trigger_npm_install(self):
        root = self._node_project()
        with patch("mcp_processes.subprocess.run") as run:
            _ensure_node_dependencies(sys.executable, str(root))
        run.assert_not_called()

    def test_node_dependency_install_failure_is_reported(self):
        root = self._node_project()
        failed = SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="npm error missing package",
        )
        with (
            patch("mcp_processes.shutil.which", return_value="npm"),
            patch("mcp_processes.subprocess.run", return_value=failed),
        ):
            with self.assertRaises(MCPProcessError) as raised:
                _ensure_node_dependencies("node", str(root))
        self.assertIn("Automatic Node.js dependency setup failed", str(raised.exception))
        self.assertIn("npm error missing package", str(raised.exception))

    def _server(self, script, **overrides):
        record = {
            "id": "local-test",
            "name": "Local test",
            "transport": "stdio",
            "enabled": True,
            "command": sys.executable,
            "args": ["-u", "-c", script],
            "cwd": "",
        }
        record.update(overrides)
        return record

    def test_starts_stdio_child_exposes_protocol_pipes_and_stops_cleanly(self):
        script = """import os, sys
print('ready', flush=True)
print(os.environ['MCP_TEST_SECRET'], file=sys.stderr, flush=True)
for line in sys.stdin:
    print('reply:' + line.strip(), flush=True)
"""
        supervisor = MCPProcessSupervisor(max_stderr_lines=4)
        managed = supervisor.start(
            self._server(script),
            {"env": {"MCP_TEST_SECRET": "private-process-secret"}},
        )
        self.addCleanup(supervisor.stop_all)

        self.assertTrue(managed.is_running)
        self.assertEqual(managed.process.stdout.readline().strip(), "ready")
        managed.process.stdin.write("ping\n")
        managed.process.stdin.flush()
        self.assertEqual(managed.process.stdout.readline().strip(), "reply:ping")

        return_code = supervisor.stop("local-test")
        self.assertEqual(return_code, 0)
        self.assertFalse(managed.is_running)
        self.assertIsNone(supervisor.get("local-test"))
        diagnostics = "\n".join(managed.diagnostics())
        self.assertIn("[REDACTED]", diagnostics)
        self.assertNotIn("private-process-secret", diagnostics)

    def test_stderr_capture_is_bounded(self):
        script = (
            "import sys; "
            "[print('diagnostic-' + str(i), file=sys.stderr, flush=True) for i in range(10)]; "
            "print('ready', flush=True); "
            "sys.stdin.read()"
        )
        supervisor = MCPProcessSupervisor(max_stderr_lines=3, max_stderr_line_chars=32)
        managed = supervisor.start(self._server(script))
        self.addCleanup(supervisor.stop_all)

        self.assertEqual(managed.process.stdout.readline().strip(), "ready")
        supervisor.stop("local-test")
        lines = managed.diagnostics()
        self.assertLessEqual(len(lines), 3)
        self.assertLessEqual(max((len(line) for line in lines), default=0), 32)

    def test_rejects_disabled_and_non_stdio_servers(self):
        supervisor = MCPProcessSupervisor()
        with self.assertRaisesRegex(MCPProcessError, "disabled"):
            supervisor.start(self._server("print('no')", enabled=False))
        with self.assertRaisesRegex(MCPProcessError, "local stdio"):
            supervisor.start(self._server("print('no')", transport="http"))

    def test_rejects_invalid_command_arguments_environment_and_working_directory(self):
        supervisor = MCPProcessSupervisor()
        invalid_servers = (
            self._server("print('no')", command=""),
            self._server("print('no')", args="not-a-list"),
            self._server("print('no')", args=["x\x00y"]),
            self._server("print('no')", cwd=str(Path(tempfile.gettempdir()) / "missing-mcp-cwd")),
        )
        for server in invalid_servers:
            with self.subTest(server=server), self.assertRaises(MCPProcessError):
                supervisor.start(server)

        with self.assertRaises(MCPProcessError):
            supervisor.start(
                self._server("print('no')"),
                {"env": {"BAD=NAME": "value"}},
            )

    def test_rejects_duplicate_running_process_and_unknown_command(self):
        supervisor = MCPProcessSupervisor()
        managed = supervisor.start(self._server("import time; time.sleep(30)"))
        self.addCleanup(supervisor.stop_all)

        with self.assertRaisesRegex(MCPProcessError, "already has a running process"):
            supervisor.start(self._server("print('duplicate')"))

        with self.assertRaisesRegex(MCPProcessError, "Could not start"):
            supervisor.start(
                self._server(
                    "print('no')",
                    id="bad-command",
                    command="not-a-real-mcp-command-xyz",
                )
            )

        self.assertTrue(managed.is_running)

    def test_stop_all_stops_every_managed_child(self):
        supervisor = MCPProcessSupervisor()
        first = self._server("import time; time.sleep(30)")
        second = self._server("import time; time.sleep(30)", id="second")
        first_process = supervisor.start(first)
        second_process = supervisor.start(second)
        results = supervisor.stop_all(graceful_timeout=0.1, terminate_timeout=2.0)

        self.assertEqual(set(results), {"local-test", "second"})
        self.assertFalse(first_process.is_running)
        self.assertFalse(second_process.is_running)
        self.assertEqual(supervisor.stop_all(), {})

    def test_stop_all_attempts_remaining_children_after_one_stop_fails(self):
        supervisor = MCPProcessSupervisor()
        attempted = []

        class FakeManagedProcess:
            def __init__(self, server_id, *, fail=False):
                self.server_id = server_id
                self.fail = fail

            def stop(self, **_kwargs):
                attempted.append(self.server_id)
                if self.fail:
                    raise MCPProcessError("simulated process-stop failure")
                return 0

        first = FakeManagedProcess("first", fail=True)
        second = FakeManagedProcess("second")
        supervisor._processes = {"first": first, "second": second}

        with self.assertRaisesRegex(MCPProcessError, "could not be stopped"):
            supervisor.stop_all()

        self.assertEqual(attempted, ["first", "second"])
        self.assertIs(supervisor.get("first"), first)
        self.assertIsNone(supervisor.get("second"))

        # A later shutdown attempt can retry the failed child.
        first.fail = False
        results = supervisor.stop_all()
        self.assertEqual(attempted, ["first", "second", "first"])
        self.assertEqual(results, {"first": 0})
        self.assertEqual(supervisor.stop_all(), {})

    def test_individual_stop_failure_keeps_child_available_for_retry(self):
        supervisor = MCPProcessSupervisor()

        class FakeManagedProcess:
            def __init__(self):
                self.fail = True
                self.calls = 0

            def stop(self, **_kwargs):
                self.calls += 1
                if self.fail:
                    raise MCPProcessError("simulated process-stop failure")
                return 0

        managed = FakeManagedProcess()
        supervisor._processes["retryable"] = managed

        with self.assertRaisesRegex(MCPProcessError, "simulated process-stop failure"):
            supervisor.stop("retryable")

        self.assertIs(supervisor.get("retryable"), managed)
        managed.fail = False
        self.assertEqual(supervisor.stop("retryable"), 0)
        self.assertEqual(managed.calls, 2)
        self.assertIsNone(supervisor.get("retryable"))

    def test_first_party_processes_receive_shared_app_data_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            app_data = Path(temporary) / "workspace-data"
            supervisor = MCPProcessSupervisor(app_data_dir=app_data)
            script = (
                "import json, os, sys; "
                "print(json.dumps({k: os.environ.get(k) for k in "
                "('AI_WORKSPACE_DATA_DIR','AI_WORKSPACE_MEMORY_DIR','WORKSPACE_MCP_SETTINGS_PATH')}), flush=True); "
                "sys.stdin.read()"
            )
            memory = supervisor.start(self._server(script, integration_role="memory"))
            self.addCleanup(supervisor.stop_all)
            memory_env = json.loads(memory.process.stdout.readline())
            self.assertEqual(memory_env["AI_WORKSPACE_DATA_DIR"], str(app_data.resolve()))
            self.assertEqual(memory_env["AI_WORKSPACE_MEMORY_DIR"], str((app_data / "memory").resolve()))
            self.assertIsNone(memory_env["WORKSPACE_MCP_SETTINGS_PATH"])

            workspace = supervisor.start(self._server(
                script, id="workspace-integration", integration_role="workspace"
            ))
            workspace_env = json.loads(workspace.process.stdout.readline())
            self.assertEqual(workspace_env["AI_WORKSPACE_DATA_DIR"], str(app_data.resolve()))
            self.assertTrue(workspace_env["WORKSPACE_MCP_SETTINGS_PATH"].endswith(
                str(Path("mcp-workspace") / "workspace-integration" / "workspace-settings.json")
            ))
            self.assertIsNone(workspace_env["AI_WORKSPACE_MEMORY_DIR"])

    def test_generic_process_environment_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            supervisor = MCPProcessSupervisor(app_data_dir=Path(temporary) / "workspace-data")
            script = "import os, sys; print(os.environ.get('AI_WORKSPACE_DATA_DIR') or 'none', flush=True); sys.stdin.read()"
            process = supervisor.start(self._server(script))
            self.addCleanup(supervisor.stop_all)
            self.assertEqual(process.process.stdout.readline().strip(), "none")

    def test_dependency_free_node_projects_skip_npm_install(self):
        root = self._node_project()
        (root / "package.json").write_text(
            '{"name":"no-deps","scripts":{"start":"node server.mjs"}}',
            encoding="utf-8",
        )
        with patch("mcp_processes.subprocess.run") as run:
            _ensure_node_dependencies("node", str(root))
        run.assert_not_called()

    def test_windows_batch_files_use_cmd_wrapper_without_shell_true(self):
        result = build_process_args(
            [r"C:\Program Files\MCP\server.cmd", "--mode", "safe"],
            platform="nt",
            comspec=r"C:\Windows\System32\cmd.exe",
        )
        self.assertIsInstance(result, str)
        self.assertIn("/d /s /c", result)
        self.assertIn("server.cmd", result)
        self.assertIn('"C:\\Program Files\\MCP\\server.cmd"', result)


if __name__ == "__main__":
    unittest.main()
