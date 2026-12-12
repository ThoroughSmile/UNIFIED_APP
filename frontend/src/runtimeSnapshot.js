function isRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function displayText(value) {
  if (typeof value === "string") return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return "";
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

    const loadedInstances = normalizeLoadedInstances(model.loaded_instances).map((instance, index) => ({
      ...instance,
      id: displayText(instance.id ?? instance.instance_id ?? instance.key) || `instance-${index + 1}`,
      config: isRecord(instance.config) ? instance.config : {},
    }));
    const reasoning = isRecord(model.reasoning) ? model.reasoning : {};
    const capabilities = isRecord(model.capabilities) ? model.capabilities : {};
    const reasoningOptions = Array.isArray(reasoning.allowed_options)
      ? reasoning.allowed_options.filter((option) => typeof option === "string")
      : [];
    const rawQuantization = model.quantization;
    const quantization = typeof rawQuantization === "string"
      ? rawQuantization
      : isRecord(rawQuantization)
        ? {
          ...rawQuantization,
          name: displayText(rawQuantization.name) || "Unspecified",
          bits_per_weight: Number.isFinite(rawQuantization.bits_per_weight)
            ? rawQuantization.bits_per_weight : null,
        }
        : null;

    return {
      ...model,
      id: String(id),
      key: String(model.key ?? id),
      name: displayText(model.name) || displayText(model.display_name) || String(id),
      publisher: displayText(model.publisher),
      type: displayText(model.type) || "llm",
      architecture: displayText(model.architecture),
      parameters: displayText(model.parameters),
      size_bytes: Number.isFinite(model.size_bytes) ? model.size_bytes : null,
      max_context_length: Number.isFinite(model.max_context_length) ? model.max_context_length : null,
      is_loaded: model.is_loaded === true || loadedInstances.length > 0,
      loaded_instances: loadedInstances,
      capabilities,
      reasoning: { ...reasoning, allowed_options: reasoningOptions },
      quantization,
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
    system_memory: isRecord(snapshot.system_memory) ? {
      total_gb: Number.isFinite(snapshot.system_memory.total_gb) ? snapshot.system_memory.total_gb : null,
      used_gb: Number.isFinite(snapshot.system_memory.used_gb) ? snapshot.system_memory.used_gb : null,
      available_gb: Number.isFinite(snapshot.system_memory.available_gb) ? snapshot.system_memory.available_gb : null,
      used_percent: Number.isFinite(snapshot.system_memory.used_percent) ? snapshot.system_memory.used_percent : null,
    } : null,
    message: typeof snapshot.message === "string" ? snapshot.message : null,
  };
}
