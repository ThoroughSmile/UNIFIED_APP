import test from "node:test";
import assert from "node:assert/strict";
import { openAvailablePluginSessions } from "./lmstudio_plugins.mjs";

test("a denied MCP plugin does not block healthy plugin sessions", async () => {
  const opened = [];
  const client = {
    plugins: {
      async pluginTools(pluginId) {
        opened.push(pluginId);
        if (pluginId === "mcp/restricted") {
          throw new Error("Permission denied to use plugin 'mcp/restricted'.");
        }
        return { tools: [{ name: pluginId + "_search" }] };
      },
    },
  };

  const result = await openAvailablePluginSessions(client, [
    "mcp/restricted",
    "mcp/healthy",
  ]);

  assert.deepEqual(opened, ["mcp/restricted", "mcp/healthy"]);
  assert.equal(result.available.length, 1);
  assert.equal(result.available[0].pluginId, "mcp/healthy");
  assert.deepEqual(result.available[0].session.tools, [
    { name: "mcp/healthy_search" },
  ]);
  assert.equal(result.unavailable.length, 1);
  assert.equal(result.unavailable[0].pluginId, "mcp/restricted");
  assert.match(result.unavailable[0].error.message, /Permission denied/);
});

test("an unavailable MCP server is isolated without throwing", async () => {
  const result = await openAvailablePluginSessions({
    plugins: {
      async pluginTools() {
        throw new Error("Server is not running.");
      },
    },
  }, ["mcp/offline"]);

  assert.equal(result.available.length, 0);
  assert.equal(result.unavailable.length, 1);
  assert.equal(result.unavailable[0].pluginId, "mcp/offline");
});

test("an empty integration list opens no MCP sessions", async () => {
  const result = await openAvailablePluginSessions({
    plugins: { async pluginTools() { throw new Error("Should not be called."); } },
  }, []);

  assert.deepEqual(result, { available: [], unavailable: [] });
});
