import sys
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from mcp_policy import MCPToolPolicy, MCPToolPolicyError


class MCPToolPolicyTests(unittest.TestCase):
    def setUp(self):
        self.server = {
            "id": "local",
            "enabled": True,
            "disabled_tools": ["delete_file"],
            "allowed_tools": ["read_file", "search_files"],
        }
        self.tools = [
            {"name": "read_file", "description": "Read a file"},
            {"name": "delete_file", "description": "Delete a file"},
            {"name": "search_files", "description": "Search files"},
        ]

    def test_management_inventory_keeps_disabled_tools_available_to_reenable(self):
        visible = MCPToolPolicy.filter_discoverable_tools(self.server, self.tools)

        self.assertEqual(
            [tool["name"] for tool in visible],
            ["read_file", "delete_file", "search_files"],
        )
        self.assertEqual(
            [tool["name"] for tool in self.tools],
            ["read_file", "delete_file", "search_files"],
        )
        with self.assertRaisesRegex(MCPToolPolicyError, "disabled by MCP policy"):
            MCPToolPolicy.authorize_tool_call(self.server, "delete_file", self.tools)

    def test_enabled_tool_is_authorized_only_when_present_in_current_inventory(self):
        self.assertTrue(
            MCPToolPolicy.authorize_tool_call(self.server, "read_file", self.tools)
        )

        with self.assertRaisesRegex(MCPToolPolicyError, "not in the current MCP inventory"):
            MCPToolPolicy.authorize_tool_call(self.server, "unknown_tool", self.tools)

    def test_unapproved_tool_is_denied_by_default(self):
        unapproved_server = {
            "id": "fresh",
            "enabled": True,
            "disabled_tools": [],
        }
        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            MCPToolPolicy.authorize_tool_call(unapproved_server, "read_file", self.tools)

    def test_disabled_tool_is_denied_even_if_caller_has_stale_inventory(self):
        with self.assertRaisesRegex(MCPToolPolicyError, "disabled by MCP policy"):
            MCPToolPolicy.authorize_tool_call(self.server, "delete_file", self.tools)

    def test_server_disabled_blocks_discovery_and_invocation(self):
        disabled_server = dict(self.server, enabled=False)

        self.assertEqual(
            MCPToolPolicy.filter_discoverable_tools(disabled_server, self.tools),
            [],
        )
        with self.assertRaisesRegex(MCPToolPolicyError, "server is disabled"):
            MCPToolPolicy.authorize_tool_call(disabled_server, "read_file", self.tools)

    def test_invalid_or_unavailable_policy_fails_closed(self):
        for invalid in (
            {"enabled": "true", "disabled_tools": [], "allowed_tools": ["read_file"]},
            {"enabled": True, "disabled_tools": None, "allowed_tools": ["read_file"]},
            {"enabled": True, "disabled_tools": [], "allowed_tools": None},
            {"enabled": True, "disabled_tools": [], "allowed_tools": ["read_file", "read_file"]},
            {"enabled": True, "disabled_tools": ["read_file", "read_file"]},
            {"enabled": True, "disabled_tools": [" read_file"]},
            {"enabled": True, "disabled_tools": [42]},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(MCPToolPolicyError):
                    MCPToolPolicy.filter_discoverable_tools(invalid, self.tools)
                with self.assertRaises(MCPToolPolicyError):
                    MCPToolPolicy.authorize_tool_call(invalid, "read_file", self.tools)

    def test_unavailable_or_malformed_inventory_fails_closed_for_calls(self):
        for inventory in (None, {}, "read_file"):
            with self.subTest(inventory=inventory):
                with self.assertRaises(MCPToolPolicyError):
                    MCPToolPolicy.authorize_tool_call(self.server, "read_file", inventory)

    def test_malformed_tool_names_are_not_exposed(self):
        tools = [
            {"name": "valid_tool"},
            {"name": ""},
            {"name": " padded "},
            {"name": None},
            "not-a-tool-object",
        ]
        visible = MCPToolPolicy.filter_discoverable_tools(self.server, tools)
        self.assertEqual(visible, [{"name": "valid_tool"}])

    def test_policy_is_rechecked_after_a_tool_is_disabled(self):
        current_server = dict(self.server)
        self.assertTrue(
            MCPToolPolicy.authorize_tool_call(current_server, "read_file", self.tools)
        )

        current_server = dict(current_server, disabled_tools=["read_file"])
        with self.assertRaisesRegex(MCPToolPolicyError, "disabled by MCP policy"):
            MCPToolPolicy.authorize_tool_call(current_server, "read_file", self.tools)


    def test_allow_all_mode_still_honors_server_and_tool_safety(self):
        server = dict(self.server, approval_mode="allow_all", allowed_tools=[])
        self.assertTrue(MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools))
        with self.assertRaisesRegex(MCPToolPolicyError, "disabled by MCP policy"):
            MCPToolPolicy.authorize_tool_call(server, "delete_file", self.tools)

    def test_ask_each_call_requires_a_fresh_approval(self):
        server = dict(self.server, approval_mode="ask_each_call", allowed_tools=[])
        self.assertTrue(
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools, for_discovery=True)
        )
        with self.assertRaisesRegex(MCPToolPolicyError, "requires approval"):
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools)
        self.assertTrue(
            MCPToolPolicy.authorize_tool_call(
                server, "read_file", self.tools, approved_for_call=True
            )
        )

    def test_off_tool_stays_in_management_inventory_but_is_not_authorized(self):
        server = dict(self.server, tool_approvals={"read_file": "off"})
        visible = MCPToolPolicy.filter_discoverable_tools(server, self.tools)
        self.assertIn("read_file", [item["name"] for item in visible])
        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools)

    def test_per_tool_approval_map_overrides_legacy_server_defaults(self):
        server = {
            "enabled": True,
            "approval_mode": "allow_all",
            "tool_approvals": {"read_file": "off", "delete_file": "ask", "search_files": "allow"},
        }
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "read_file"), "off")
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "delete_file"), "ask")
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "search_files"), "allow")
        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools)
        with self.assertRaisesRegex(MCPToolPolicyError, "requires approval"):
            MCPToolPolicy.authorize_tool_call(server, "delete_file", self.tools)
        self.assertTrue(MCPToolPolicy.authorize_tool_call(
            server, "delete_file", self.tools, approved_for_call=True
        ))
        self.assertTrue(MCPToolPolicy.authorize_tool_call(server, "search_files", self.tools))

    def test_off_tool_stays_in_management_inventory_but_is_not_authorized(self):
        server = dict(self.server, tool_approvals={"read_file": "off"})
        visible = MCPToolPolicy.filter_discoverable_tools(server, self.tools)
        self.assertIn("read_file", [item["name"] for item in visible])
        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools)

    def test_per_tool_approval_map_overrides_legacy_server_defaults(self):
        server = {
            "enabled": True,
            "approval_mode": "allow_all",
            "tool_approvals": {"read_file": "off", "delete_file": "ask", "search_files": "allow"},
        }
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "read_file"), "off")
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "delete_file"), "ask")
        self.assertEqual(MCPToolPolicy.get_tool_approval(server, "search_files"), "allow")
        with self.assertRaisesRegex(MCPToolPolicyError, "not been explicitly approved"):
            MCPToolPolicy.authorize_tool_call(server, "read_file", self.tools)
        with self.assertRaisesRegex(MCPToolPolicyError, "requires approval"):
            MCPToolPolicy.authorize_tool_call(server, "delete_file", self.tools)
        self.assertTrue(MCPToolPolicy.authorize_tool_call(
            server, "delete_file", self.tools, approved_for_call=True
        ))
        self.assertTrue(MCPToolPolicy.authorize_tool_call(server, "search_files", self.tools))


if __name__ == "__main__":
    unittest.main()
