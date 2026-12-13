import test from "node:test";
import assert from "node:assert/strict";
import { normalizeRuntimeSnapshot } from "./runtimeSnapshot.js";

test("normalizes a disconnected server response into a safe empty library", () => {
  const snapshot = normalizeRuntimeSnapshot({
    connected: false,
    api_mode: "unavailable",
    models: null,
    integrations: null,
  });

  assert.equal(snapshot.connected, false);
  assert.equal(snapshot.api_mode, "unavailable");
  assert.deepEqual(snapshot.models, []);
  assert.deepEqual(snapshot.integrations, []);
  assert.equal(snapshot.system_memory, null);
});

test("normalizes object-shaped loaded instances before rendering", () => {
  const snapshot = normalizeRuntimeSnapshot({
    connected: true,
    api_mode: "lm_studio_native",
    models: [{
      key: "publisher/model",
      loaded_instances: {
        "instance-1": { id: "instance-1", config: { context_length: 8192 } },
      },
      reasoning: { allowed_options: ["off", "low", null, 7] },
      capabilities: ["vision"],
      quantization: { name: "Q4_K_M", bits_per_weight: 4.8 },
      parameters: { unexpected: "object" },
      format: 5,
    }],
  });

  assert.equal(snapshot.models.length, 1);
  assert.equal(snapshot.models[0].id, "publisher/model");
  assert.equal(snapshot.models[0].is_loaded, true);
  assert.deepEqual(snapshot.models[0].loaded_instances, [
    { id: "instance-1", config: { context_length: 8192 } },
  ]);
  assert.deepEqual(snapshot.models[0].reasoning.allowed_options, ["off", "low"]);
  assert.deepEqual(snapshot.models[0].capabilities, {});
  assert.deepEqual(snapshot.models[0].quantization, { name: "Q4_K_M", bits_per_weight: 4.8 });
  assert.equal(snapshot.models[0].parameters, "");
  assert.equal(snapshot.models[0].format, null);
});

test("filters invalid model entries and supplies safe defaults", () => {
  const snapshot = normalizeRuntimeSnapshot({
    connected: true,
    models: [
      null,
      {},
      { id: "valid-model", loaded_instances: "unexpected", reasoning: "unsupported" },
    ],
  });

  assert.equal(snapshot.models.length, 1);
  assert.equal(snapshot.models[0].id, "valid-model");
  assert.equal(snapshot.models[0].name, "valid-model");
  assert.equal(snapshot.models[0].type, "llm");
  assert.equal(snapshot.models[0].is_loaded, false);
  assert.deepEqual(snapshot.models[0].loaded_instances, []);
  assert.deepEqual(snapshot.models[0].reasoning.allowed_options, []);
});
