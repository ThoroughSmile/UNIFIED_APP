function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function normalizeLoadedInstances(value) {
  if (Array.isArray(value)) {
    return value.filter(isRecord);
  }
  if (!isRecord(value)) {
    return [];
  }
  if (value.id || value.instance_id || value.config) {
    return [value];
  }
  return Object.values(value).filter(isRecord);
}

export function normalizeRuntimeSnapshot(value) {
  const snapshot = isRecord(value) ? value : {};
  const rawModels = Array.isArray(snapshot.models) ? snapshot.models : [];
  const models = rawModels.filter(isRecord).map((model) => {
    const id = model.id ?? model.key;
    if (id == null || String(id).trim() === "") {
      return null;
    }

    const loadedInstances = normalizeLoadedInstances(model.loaded_instances);
    const reasoning = isRecord(model.reasoning) ? model.reasoning : {};
    const capabilities = isRecord(model.capabilities) ? model.capabilities : {};
    const reasoningOptions = Array.isArray(reasoning.allowed_options)
      ? reasoning.allowed_options.filter((option) => typeof option === "string")
      : [];

    return {
      ...model,
      id: String(id),
      key: String(model.key ?? id),
      name: typeof model.name === "string" && model.name.trim()
        ? model.name : String(model.display_name ?? id),
      type: typeof model.type === "string" ? model.type : "llm",
      is_loaded: model.is_loaded === true || loadedInstances.length > 0,
      loaded_instances: loadedInstances,
      capabilities,
      reasoning: { ...reasoning, allowed_options: reasoningOptions },
      quantization: typeof model.quantization === "string" || isRecord(model.quantization)
        ? model.quantization : null,
      format: typeof model.format === "string" ? model.format : null,
    };
  }).filter(Boolean);

  return {
    ...snapshot,
    connected: snapshot.connected === true,
    api_mode: typeof snapshot.api_mode === "string" ? snapshot.api_mode : "unavailable",
    models,
    integrations: Array.isArray(snapshot.integrations)
      ? snapshot.integrations.filter((item) => typeof item === "string") : [],
    system_memory: isRecord(snapshot.system_memory) ? snapshot.system_memory : null,
    message: typeof snapshot.message === "string" ? snapshot.message : null,
  };
}
