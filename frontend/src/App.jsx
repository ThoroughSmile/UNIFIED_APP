import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { normalizeRuntimeSnapshot } from "./runtimeSnapshot.js";

async function apiJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const raw = await response.text();
    let detail = raw;
    try {
      const body = JSON.parse(raw);
      detail = body.detail || body.message || raw;
    } catch {
      // Keep the plain-text response as the error detail.
    }
    throw new Error(detail || "Workspace API returned HTTP " + response.status);
  }
  return response.status === 204 ? null : response.json();
}

const DEFAULT_MODEL_LOAD_SETTINGS = {
  context_length: 10240,
  eval_batch_size: null,
  flash_attention: null,
  offload_kv_cache_to_gpu: null,
  num_experts: null,
};

const DEFAULT_MODEL_GENERATION_SETTINGS = {
  system_prompt: "",
  temperature: 0.7,
  top_p: 1,
  top_k: null,
  min_p: null,
  repeat_penalty: 1,
  max_output_tokens: 512,
  reasoning: "auto",
};

function makeModelProfile(model, savedProfile) {
  return {
    model_key: model?.id || savedProfile?.model_key || "",
    display_name: model?.name || savedProfile?.display_name || savedProfile?.model_key || "",
    load_settings: { ...DEFAULT_MODEL_LOAD_SETTINGS, ...(savedProfile?.load_settings || {}) },
    generation_settings: { ...DEFAULT_MODEL_GENERATION_SETTINGS, ...(savedProfile?.generation_settings || {}) },
  };
}

function optionalNumber(value) {
  return value === "" || value == null ? null : Number(value);
}

function formatDuration(milliseconds) {
  if (milliseconds == null || !Number.isFinite(milliseconds)) return "—";
  if (milliseconds < 1000) return Math.round(milliseconds) + " ms";
  return (milliseconds / 1000).toFixed(2) + " s";
}

function formatRate(value) {
  return value == null || !Number.isFinite(value) ? "—" : value.toFixed(2) + " tok/s";
}

function formatGb(value) {
  return value == null || !Number.isFinite(value) ? "—" : value.toFixed(2) + " GB";
}

function formatBytes(value) {
  if (!value || !Number.isFinite(value)) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let number = value;
  let unit = 0;
  while (number >= 1024 && unit < units.length - 1) {
    number /= 1024;
    unit += 1;
  }
  return number.toFixed(unit > 1 ? 1 : 0) + " " + units[unit];
}

function formatQuantization(value) {
  if (typeof value === "string") return value;
  if (!value || typeof value !== "object") return "Unspecified";
  const parts = [value.name];
  if (value.bits_per_weight != null) parts.push(value.bits_per_weight + " bpw");
  return parts.filter(Boolean).join(" · ") || "Unspecified";
}

function ResponseMetrics({ metrics, compact = false }) {
  if (!metrics) return null;
  const items = [
    ["Input", metrics.input_tokens ?? metrics.prompt_tokens],
    ["Output", metrics.total_output_tokens ?? metrics.completion_tokens],
    ["Reasoning", metrics.reasoning_output_tokens ?? metrics.reasoning_tokens],
    ["Visible output", metrics.visible_output_tokens],
    ["Prompt processing", formatDuration(metrics.prompt_processing_ms)],
    ["Prompt speed", formatRate(metrics.prompt_tokens_per_second)],
    ["Time to first token", formatDuration(metrics.time_to_first_token_ms)],
    ["Generation", formatDuration(metrics.generation_duration_ms)],
    ["Generation speed", formatRate(metrics.tokens_per_second ?? metrics.output_tokens_per_second)],
    ["MCP integrations", metrics.integrations_available],
    ["Tool calls", metrics.tool_calls?.length],
    ["Model load", formatDuration(metrics.model_load_time_ms)],
    ["System RAM before", formatGb(metrics.system_ram_before_gb)],
    ["System RAM peak", metrics.system_ram_peak_gb == null
      ? "—"
      : formatGb(metrics.system_ram_peak_gb) + (metrics.system_ram_peak_percent == null ? "" : " · " + metrics.system_ram_peak_percent + "%")],
    ["RAM increase", formatGb(metrics.system_ram_increase_gb)],
    ["System CPU average", metrics.system_cpu_average_percent == null ? "—" : metrics.system_cpu_average_percent + "%"],
    ["System CPU peak", metrics.system_cpu_peak_percent == null ? "—" : metrics.system_cpu_peak_percent + "%"],
    ["Total", formatDuration(metrics.total_duration_ms)],
  ];
  return (
    <div className={"response-metrics" + (compact ? " compact" : "")}>
      <div className="metrics-heading">PERFORMANCE</div>
      <div className="metrics-grid">
        {items.map(([label, value]) => (
          <div className="metric" key={label}>
            <span>{label}</span>
            <strong>{value == null ? "—" : value}</strong>
          </div>
        ))}
      </div>
      {metrics.system_ram_peak_gb != null && (
        <p className="metrics-note">RAM and CPU figures cover the whole computer during this run, not just the model process.</p>
      )}
      {metrics.runtime_api === "openai_compatible" && (
        <p className="metrics-note">This runtime does not expose all native timing measurements.</p>
      )}
      {metrics.unsupported_settings?.length > 0 && (
        <p className="metrics-note">Not applied by this runtime: {metrics.unsupported_settings.join(", ")}.</p>
      )}
    </div>
  );
}

function ReasoningPanel({ text }) {
  if (!text) return null;
  return (
    <details className="reasoning-panel">
      <summary>Model reasoning</summary>
      <div className="reasoning-content">{text}</div>
    </details>
  );
}

function ToolCallsPanel({ toolCalls }) {
  if (!toolCalls?.length) return null;
  const completed = toolCalls.filter((call) => call.status === "complete").length;
  return (
    <details className="tool-calls-panel">
      <summary>Tool activity · {completed}/{toolCalls.length} completed</summary>
      <div className="tool-calls-list">
        {toolCalls.map((call) => (
          <article className="tool-call-item" key={call.call_id}>
            <div className="tool-call-heading">
              <strong>{call.tool}</strong>
              <span className={"tool-call-status " + (call.status || "running")}>
                {call.status === "complete" ? "Completed" : call.status === "failed" ? "Failed" : call.status === "interrupted" ? "Interrupted" : "Running"}
              </span>
            </div>
            {call.provider_info?.plugin_id && <div className="tool-call-provider">{call.provider_info.plugin_id}</div>}
            {call.provider_info?.server_label && <div className="tool-call-provider">{call.provider_info.server_label}</div>}
            {call.arguments != null && <pre>{JSON.stringify(call.arguments, null, 2)}</pre>}
            {call.output && <pre>{call.output}</pre>}
            {call.reason && <p>{call.reason}</p>}
          </article>
        ))}
      </div>
    </details>
  );
}

function ModelMeta({ model }) {
  const quantization = typeof model.quantization === "string"
    ? model.quantization
    : model.quantization?.name;
  const quantBits = typeof model.quantization === "object" && model.quantization?.bits_per_weight
    ? model.quantization.bits_per_weight + " bpw"
    : null;
  const parts = [
    model.parameters,
    quantization,
    quantBits,
    model.architecture,
    model.format?.toUpperCase(),
  ].filter(Boolean);
  return (
    <div className="model-meta">
      {parts.map((part, index) => <span key={index}>{part}</span>)}
      {model.size_bytes ? <span>{formatBytes(model.size_bytes)}</span> : null}
    </div>
  );
}

function ModelStatus({ loaded }) {
  return (
    <span className={"model-state " + (loaded ? "loaded" : "unloaded")}>
      <i />{loaded ? "Loaded" : "Not loaded"}
    </span>
  );
}

function RunCard({ run, active, comparing, onOpen, onCompare }) {
  const date = new Date(run.created_at);
  const output = run.metrics?.total_output_tokens ?? run.metrics?.completion_tokens;
  const speed = run.metrics?.tokens_per_second ?? run.metrics?.output_tokens_per_second;
  return (
    <article className={"run-card" + (active ? " active" : "")}>
      <button className="run-open" type="button" onClick={onOpen}>
        <div className="run-card-top">
          <strong>{run.model_name || run.model_key}</strong>
          <span>{date.toLocaleString()}</span>
        </div>
        <div className="run-card-subtitle">{run.test_name} · {run.status}</div>
        <p>{run.prompt}</p>
        <div className="run-card-stats">
          {output != null ? output + " output tokens" : "Token count unavailable"}
          <span>·</span>
          {formatRate(speed)}
          {run.rating ? <span>· {run.rating}/5</span> : null}
        </div>
      </button>
      <button
        className={"compare-toggle" + (comparing ? " selected" : "")}
        type="button"
        onClick={onCompare}
        title={comparing ? "Remove from comparison" : "Add to comparison"}
      >
        {comparing ? "✓ Comparing" : "Compare"}
      </button>
    </article>
  );
}

export default function App() {
  const [tab, setTab] = useState("models");
  const [connection, setConnection] = useState({
    connected: false, api_mode: "unavailable", models: [], message: "Checking model server…",
  });
  const [connectionRefreshing, setConnectionRefreshing] = useState(true);
  const connectionRefreshSequenceRef = useRef(0);
  const [selectedModel, setSelectedModel] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [loadContext, setLoadContext] = useState("10240");
  const [modelProfiles, setModelProfiles] = useState({});
  const [profileDraft, setProfileDraft] = useState(null);
  const [profileSaving, setProfileSaving] = useState(false);
  const [lastLoadInfo, setLastLoadInfo] = useState(null);
  const [tests, setTests] = useState([]);
  const [runs, setRuns] = useState([]);
  const [selectedTestId, setSelectedTestId] = useState("");
  const [testName, setTestName] = useState("");
  const [testCategory, setTestCategory] = useState("Custom");
  const [testPrompt, setTestPrompt] = useState("");
  const [systemPrompt, setSystemPrompt] = useState("");
  const [temperature, setTemperature] = useState("0.7");
  const [topP, setTopP] = useState("1");
  const [topK, setTopK] = useState("");
  const [minP, setMinP] = useState("");
  const [repeatPenalty, setRepeatPenalty] = useState("1");
  const [maxOutputTokens, setMaxOutputTokens] = useState("512");
  const [reasoning, setReasoning] = useState("auto");
  const [testSaving, setTestSaving] = useState(false);
  const [running, setRunning] = useState(false);
  const [runProgress, setRunProgress] = useState(null);
  const [liveResponse, setLiveResponse] = useState("");
  const [liveReasoning, setLiveReasoning] = useState("");
  const [liveMetrics, setLiveMetrics] = useState(null);
  const [runError, setRunError] = useState("");
  const [activeRunId, setActiveRunId] = useState("");
  const [compareIds, setCompareIds] = useState([]);
  const [feedbackRating, setFeedbackRating] = useState(null);
  const [feedbackNotes, setFeedbackNotes] = useState("");
  const [feedbackSaving, setFeedbackSaving] = useState(false);
  const [statusMessage, setStatusMessage] = useState("");
  const [messages, setMessages] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [conversationSearch, setConversationSearch] = useState("");
  const [activeConversationId, setActiveConversationId] = useState(null);
  const [chatDraft, setChatDraft] = useState("");
  const [chatSending, setChatSending] = useState(false);
  const [chatError, setChatError] = useState("");
  const chatAbortRef = useRef(null);
  const runAbortRef = useRef(null);
  const chatBottomRef = useRef(null);
  const chatInputRef = useRef(null);
  const loadedTestIdRef = useRef("");
  const initialConversationRestoreRef = useRef(false);

  const refreshConnection = useCallback(async () => {
    const requestSequence = ++connectionRefreshSequenceRef.current;
    setConnectionRefreshing(true);
    try {
      const data = normalizeRuntimeSnapshot(await apiJson("/api/status"));
      if (requestSequence !== connectionRefreshSequenceRef.current) return data;
      setConnection(data);
      setSelectedModel((current) => current && data.models.some((item) => item.id === current)
        ? current
        : (
          data.models.find((item) => item.is_loaded && item.type === "llm")?.id
          || data.models.find((item) => item.type === "llm")?.id
          || data.models[0]?.id
          || ""
        ));
      return data;
    } catch (error) {
      const offline = normalizeRuntimeSnapshot({
        connected: false,
        api_mode: "unavailable",
        models: [],
        integrations: [],
        message: error instanceof Error ? error.message : String(error),
      });
      if (requestSequence === connectionRefreshSequenceRef.current) {
        setConnection(offline);
        setSelectedModel("");
      }
      return offline;
    } finally {
      if (requestSequence === connectionRefreshSequenceRef.current) {
        setConnectionRefreshing(false);
      }
    }
  }, []);

  const refreshModelProfiles = useCallback(async () => {
    try {
      const data = await apiJson("/api/models/settings");
      const profiles = Object.fromEntries((data.profiles || []).map((profile) => [profile.model_key, profile]));
      setModelProfiles(profiles);
      return profiles;
    } catch (error) {
      setStatusMessage("Could not load model settings: " + error.message);
      return {};
    }
  }, []);

  const refreshLabData = useCallback(async () => {
    try {
      const [testData, runData] = await Promise.all([
        apiJson("/api/lab/tests"),
        apiJson("/api/lab/runs"),
      ]);
      setTests(testData.tests || []);
      setRuns(runData.runs || []);
      setSelectedTestId((current) => current && (testData.tests || []).some((test) => test.id === current)
        ? current
        : (testData.tests?.[0]?.id || ""));
    } catch (error) {
      setStatusMessage("Could not load Model Lab data: " + error.message);
    }
  }, []);

  const refreshConversations = useCallback(async (query = "") => {
    try {
      const search = String(query || "").trim();
      const url = "/api/conversations" + (search ? "?q=" + encodeURIComponent(search) : "");
      const data = await apiJson(url);
      const items = data.conversations || [];
      setConversations(items);
      if (!initialConversationRestoreRef.current) {
        initialConversationRestoreRef.current = true;
        if (items.length) {
          const latest = await apiJson("/api/conversations/" + encodeURIComponent(items[0].id));
          setActiveConversationId(latest.conversation.id);
          setMessages((latest.messages || []).map((item) => ({
            id: item.id,
            role: item.role,
            content: item.content,
            reasoning: item.reasoning || "",
            metrics: item.metrics,
            tool_calls: item.metrics?.tool_calls || [],
          })));
        }
      }
    } catch (error) {
      setChatError("Could not load conversation history: " + error.message);
    }
  }, []);

  useEffect(() => {
    refreshConnection();
    refreshLabData();
    refreshModelProfiles();
    refreshConversations();
  }, [refreshConnection, refreshLabData, refreshModelProfiles, refreshConversations]);

  useEffect(() => {
    if (!initialConversationRestoreRef.current) return undefined;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const query = conversationSearch.trim();
        const url = "/api/conversations" + (query ? "?q=" + encodeURIComponent(query) : "");
        const data = await apiJson(url, { signal: controller.signal });
        setConversations(data.conversations || []);
      } catch (error) {
        if (error.name !== "AbortError") {
          setChatError("Could not search conversation history: " + error.message);
        }
      }
    }, 250);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [conversationSearch]);

  useEffect(() => {
    chatBottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  useEffect(() => {
    const test = tests.find((item) => item.id === selectedTestId);
    if (test && loadedTestIdRef.current !== selectedTestId) {
      loadedTestIdRef.current = selectedTestId;
      setTestName(test.name);
      setTestCategory(test.category || "Custom");
      setTestPrompt(test.prompt);
      setSystemPrompt(test.system_prompt || "");
    }
  }, [selectedTestId, tests]);

  const currentModel = useMemo(
    () => connection.models.find((item) => item.id === selectedModel) || null,
    [connection.models, selectedModel],
  );
  const isLoaded = Boolean(currentModel?.is_loaded);
  const loadedModels = connection.models.filter((item) => item.is_loaded && item.type === "llm");
  const activeRun = runs.find((run) => run.id === activeRunId) || null;
  const selectedComparisons = runs.filter((run) => compareIds.includes(run.id));

  useEffect(() => {
    if (!currentModel) {
      setProfileDraft(null);
      return;
    }
    const profile = makeModelProfile(currentModel, modelProfiles[currentModel.id]);
    const maxContext = currentModel.max_context_length;
    if (maxContext && profile.load_settings.context_length > maxContext) {
      profile.load_settings.context_length = maxContext;
    }
    setProfileDraft(profile);
    setLoadContext(String(profile.load_settings.context_length));
    setTemperature(String(profile.generation_settings.temperature));
    setTopP(String(profile.generation_settings.top_p));
    setTopK(profile.generation_settings.top_k == null ? "" : String(profile.generation_settings.top_k));
    setMinP(profile.generation_settings.min_p == null ? "" : String(profile.generation_settings.min_p));
    setRepeatPenalty(String(profile.generation_settings.repeat_penalty));
    setMaxOutputTokens(String(profile.generation_settings.max_output_tokens));
    setReasoning(profile.generation_settings.reasoning || "auto");
  }, [currentModel?.id, modelProfiles]);

  useEffect(() => {
    if (activeRun) {
      setFeedbackRating(activeRun.rating || null);
      setFeedbackNotes(activeRun.notes || "");
    }
  }, [activeRunId, runs]);

  function updateProfileSetting(section, key, value) {
    setProfileDraft((current) => current ? ({
      ...current,
      [section]: { ...current[section], [key]: value },
    }) : current);
    if (section === "load_settings" && key === "context_length") {
      setLoadContext(String(value ?? ""));
    }
  }

  async function saveModelProfile() {
    if (!profileDraft || !currentModel || profileSaving) return;
    setProfileSaving(true);
    setStatusMessage("");
    const load = profileDraft.load_settings;
    const generation = profileDraft.generation_settings;
    const payload = {
      model_key: currentModel.id,
      display_name: currentModel.name,
      load_settings: {
        context_length: Number(load.context_length || 10240),
        eval_batch_size: optionalNumber(load.eval_batch_size),
        flash_attention: load.flash_attention,
        offload_kv_cache_to_gpu: load.offload_kv_cache_to_gpu,
        num_experts: optionalNumber(load.num_experts),
      },
      generation_settings: {
        system_prompt: generation.system_prompt || "",
        temperature: Number(generation.temperature),
        top_p: Number(generation.top_p),
        top_k: optionalNumber(generation.top_k),
        min_p: optionalNumber(generation.min_p),
        repeat_penalty: Number(generation.repeat_penalty),
        max_output_tokens: Number(generation.max_output_tokens),
        reasoning: generation.reasoning || "auto",
      },
    };
    try {
      const saved = await apiJson("/api/models/settings", { method: "PUT", body: JSON.stringify(payload) });
      setModelProfiles((current) => ({ ...current, [saved.model_key]: saved }));
      setProfileDraft(makeModelProfile(currentModel, saved));
      setLoadContext(String(saved.load_settings.context_length));
      setTemperature(String(saved.generation_settings.temperature));
      setTopP(String(saved.generation_settings.top_p));
      setTopK(saved.generation_settings.top_k == null ? "" : String(saved.generation_settings.top_k));
      setMinP(saved.generation_settings.min_p == null ? "" : String(saved.generation_settings.min_p));
      setRepeatPenalty(String(saved.generation_settings.repeat_penalty));
      setMaxOutputTokens(String(saved.generation_settings.max_output_tokens));
      setReasoning(saved.generation_settings.reasoning || "auto");
      setStatusMessage("Settings saved for " + saved.display_name + ".");
    } catch (error) {
      setStatusMessage("Could not save model settings: " + error.message);
    } finally {
      setProfileSaving(false);
    }
  }

  async function resetModelProfile() {
    if (!currentModel || profileSaving) return;
    setProfileSaving(true);
    setStatusMessage("");
    try {
      await apiJson("/api/models/settings/reset", { method: "POST", body: JSON.stringify({ model_key: currentModel.id }) });
      setModelProfiles((current) => { const next = { ...current }; delete next[currentModel.id]; return next; });
      const defaults = makeModelProfile(currentModel, null);
      setProfileDraft(defaults);
      setLoadContext(String(defaults.load_settings.context_length));
      setTemperature("0.7"); setTopP("1"); setTopK(""); setMinP("");
      setRepeatPenalty("1"); setMaxOutputTokens("512"); setReasoning("auto");
      setStatusMessage("Saved settings reset to Workspace defaults.");
    } catch (error) {
      setStatusMessage("Could not reset model settings: " + error.message);
    } finally {
      setProfileSaving(false);
    }
  }

  function captureLoadedLoadSettings() {
    if (!currentModel || !profileDraft) return;
    const instance = currentModel.loaded_instances?.find((item) => item.config);
    const config = instance?.config || {};
    const nextLoad = { ...profileDraft.load_settings };
    for (const key of ["context_length", "eval_batch_size", "flash_attention", "offload_kv_cache_to_gpu", "num_experts"]) {
      if (Object.prototype.hasOwnProperty.call(config, key) && config[key] != null) {
        nextLoad[key] = config[key];
      }
    }
    if (!Object.keys(config).some((key) => ["context_length", "eval_batch_size", "flash_attention", "offload_kv_cache_to_gpu", "num_experts"].includes(key))) {
      setStatusMessage("The runtime did not expose the active load configuration for this model.");
      return;
    }
    setProfileDraft((current) => current ? ({ ...current, load_settings: nextLoad }) : current);
    if (nextLoad.context_length != null) setLoadContext(String(nextLoad.context_length));
    setStatusMessage("Copied the active load configuration into the profile draft. Save model settings to keep it.");
  }

  function exportModelProfile() {
    if (!profileDraft || !currentModel) return;
    const exported = {
      format: "local-ai-workspace-model-profile",
      format_version: 1,
      exported_at: new Date().toISOString(),
      display_name: currentModel.name,
      load_settings: profileDraft.load_settings,
      generation_settings: profileDraft.generation_settings,
    };
    const blob = new Blob([JSON.stringify(exported, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = currentModel.id.replace(/[^a-z0-9._-]+/gi, "_") + ".workspace-model-profile.json";
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    setStatusMessage("Model profile exported.");
  }

  async function importModelProfile(event) {
    const file = event.target.files?.[0];
    if (!file || !currentModel) return;
    try {
      const imported = JSON.parse(await file.text());
      if (!imported || typeof imported !== "object" || Array.isArray(imported)) {
        throw new Error("The selected JSON file does not contain a model profile.");
      }

      const base = makeModelProfile(currentModel, modelProfiles[currentModel.id]);
      const isWorkspaceProfile = Boolean(imported.load_settings && imported.generation_settings);
      const isLmStudioPreset = Boolean(imported.inference_params || imported.load_params
        || imported.config?.load || imported.config?.operation);
      if (!isWorkspaceProfile && !isLmStudioPreset) {
        throw new Error("Expected a Workspace profile export or an LM Studio preset JSON file.");
      }

      let loadSettings = { ...base.load_settings };
      let generationSettings = { ...base.generation_settings };
      const copied = [];
      const ignored = [];
      const setNumber = (target, targetKey, source, sourceKeys) => {
        for (const key of sourceKeys) {
          if (source?.[key] !== undefined && source[key] !== null && source[key] !== "") {
            const value = Number(source[key]);
            if (Number.isFinite(value)) {
              target[targetKey] = value;
              copied.push(key);
            }
            return;
          }
        }
      };

      if (isWorkspaceProfile) {
        loadSettings = { ...DEFAULT_MODEL_LOAD_SETTINGS, ...imported.load_settings };
        generationSettings = { ...DEFAULT_MODEL_GENERATION_SETTINGS, ...imported.generation_settings };
        copied.push("Workspace profile settings");
      } else {
        const inference = imported.inference_params || imported.generation_settings || {};
        const load = imported.load_params || imported.load_settings || imported.config?.load || {};

        setNumber(loadSettings, "context_length", load, ["context_length", "n_ctx"]);
        setNumber(loadSettings, "eval_batch_size", load, ["eval_batch_size", "n_batch"]);
        setNumber(loadSettings, "num_experts", load, ["num_experts", "num_experts_used"]);
        for (const [sourceKey, targetKey] of [["flash_attention", "flash_attention"], ["flash_attn", "flash_attention"]]) {
          if (typeof load[sourceKey] === "boolean") {
            loadSettings[targetKey] = load[sourceKey];
            copied.push(sourceKey);
          }
        }
        if (typeof load.offload_kv_cache_to_gpu === "boolean") {
          loadSettings.offload_kv_cache_to_gpu = load.offload_kv_cache_to_gpu;
          copied.push("offload_kv_cache_to_gpu");
        } else if (typeof load.no_kv_offload === "boolean") {
          loadSettings.offload_kv_cache_to_gpu = !load.no_kv_offload;
          copied.push("no_kv_offload");
        }

        setNumber(generationSettings, "temperature", inference, ["temperature", "temp"]);
        setNumber(generationSettings, "top_p", inference, ["top_p"]);
        setNumber(generationSettings, "top_k", inference, ["top_k"]);
        setNumber(generationSettings, "min_p", inference, ["min_p"]);
        setNumber(generationSettings, "repeat_penalty", inference, ["repeat_penalty"]);
        setNumber(generationSettings, "max_output_tokens", inference, ["max_output_tokens", "max_tokens", "n_predict"]);
        const systemPrompt = inference.system_prompt ?? inference.pre_prompt ?? inference.system;
        if (typeof systemPrompt === "string") {
          generationSettings.system_prompt = systemPrompt;
          copied.push(inference.system_prompt !== undefined ? "system_prompt" : inference.pre_prompt !== undefined ? "pre_prompt" : "system");
        }
        if (typeof inference.reasoning === "string" && inference.reasoning.length <= 32) {
          generationSettings.reasoning = inference.reasoning;
          copied.push("reasoning");
        }
        const knownInference = new Set([
          "temperature", "temp", "top_p", "top_k", "min_p", "repeat_penalty",
          "max_output_tokens", "max_tokens", "n_predict", "system_prompt", "pre_prompt",
          "system", "reasoning",
        ]);
        ignored.push(...Object.keys(inference).filter((key) => !knownInference.has(key)));
        const knownLoad = new Set([
          "context_length", "n_ctx", "eval_batch_size", "n_batch", "num_experts",
          "num_experts_used", "flash_attention", "flash_attn", "offload_kv_cache_to_gpu",
          "no_kv_offload",
        ]);
        ignored.push(...Object.keys(load).filter((key) => !knownLoad.has(key)));
      }

      const profile = makeModelProfile(currentModel, {
        display_name: currentModel.name,
        load_settings: loadSettings,
        generation_settings: generationSettings,
      });
      setProfileDraft(profile);
      setLoadContext(String(profile.load_settings.context_length));
      setTemperature(String(profile.generation_settings.temperature));
      setTopP(String(profile.generation_settings.top_p));
      setTopK(profile.generation_settings.top_k == null ? "" : String(profile.generation_settings.top_k));
      setMinP(profile.generation_settings.min_p == null ? "" : String(profile.generation_settings.min_p));
      setRepeatPenalty(String(profile.generation_settings.repeat_penalty));
      setMaxOutputTokens(String(profile.generation_settings.max_output_tokens));
      setReasoning(profile.generation_settings.reasoning || "auto");

      const sourceLabel = isLmStudioPreset ? "LM Studio preset" : "Workspace profile";
      const loadWasPresent = isWorkspaceProfile || Boolean(imported.load_params || imported.load_settings || imported.config?.load);
      const parts = [sourceLabel + " imported for " + currentModel.name + ". Copied: " + copied.join(", ") + "."];
      if (isLmStudioPreset && !loadWasPresent) {
        parts.push("This preset has no load parameters; the existing model load profile was retained.");
      }
      if (ignored.length) parts.push("Unsupported source fields were not applied: " + [...new Set(ignored)].join(", ") + ".");
      parts.push("Review and save the draft to store these settings.");
      setStatusMessage(parts.join(" "));
    } catch (error) {
      setStatusMessage("Could not import model settings: " + error.message);
    } finally {
      event.target.value = "";
    }
  }

  async function loadSelectedModel() {
    if (!currentModel || modelBusy) return;
    setModelBusy(true);
    setStatusMessage("");
    try {
      const load = profileDraft?.load_settings || DEFAULT_MODEL_LOAD_SETTINGS;
      const loadPayload = { model: currentModel.id, context_length: Number(load.context_length || loadContext || 10240) };
      for (const key of ["eval_batch_size", "flash_attention", "offload_kv_cache_to_gpu", "num_experts"]) {
        if (load[key] !== null && load[key] !== undefined && load[key] !== "") loadPayload[key] = load[key];
      }
      const loadResult = await apiJson("/api/models/load", {
        method: "POST",
        body: JSON.stringify(loadPayload),
      });
      setLastLoadInfo({
        model_id: currentModel.id,
        load_time_seconds: loadResult.result?.load_time_seconds ?? null,
        load_config: loadResult.result?.load_config ?? {},
        resource_metrics: loadResult.resource_metrics ?? null,
      });
      await refreshConnection();
      setStatusMessage("Model loaded.");
    } catch (error) {
      setStatusMessage("Could not load model: " + error.message);
    } finally {
      setModelBusy(false);
    }
  }

  async function unloadSelectedModel() {
    if (!currentModel || modelBusy) return;
    const instance = currentModel.loaded_instances?.[0];
    if (!instance?.id) {
      setStatusMessage("The runtime did not provide a loaded model instance ID.");
      return;
    }
    setModelBusy(true);
    setStatusMessage("");
    try {
      await apiJson("/api/models/unload", {
        method: "POST",
        body: JSON.stringify({ instance_id: instance.id }),
      });
      setLastLoadInfo((current) => current?.model_id === currentModel.id ? null : current);
      await refreshConnection();
      setStatusMessage("Model unloaded.");
    } catch (error) {
      setStatusMessage("Could not unload model: " + error.message);
    } finally {
      setModelBusy(false);
    }
  }

  async function deleteSelectedTest() {
    const selected = tests.find((test) => test.id === selectedTestId);
    if (!selected || selected.is_builtin) return;
    if (!window.confirm("Delete the saved test '" + selected.name + "'? Previous test results will be kept.")) return;
    try {
      await apiJson("/api/lab/tests/" + encodeURIComponent(selected.id), { method: "DELETE" });
      loadedTestIdRef.current = "";
      setSelectedTestId("");
      await refreshLabData();
      setStatusMessage("Saved test deleted. Existing test results were kept.");
    } catch (error) {
      setStatusMessage("Could not delete test: " + error.message);
    }
  }

  async function saveCustomTest() {
    if (!testName.trim() || !testPrompt.trim() || testSaving) return;
    setTestSaving(true);
    try {
      const selected = tests.find((test) => test.id === selectedTestId);
      const updating = Boolean(selected && !selected.is_builtin);
      const url = updating
        ? "/api/lab/tests/" + encodeURIComponent(selected.id)
        : "/api/lab/tests";
      const saved = await apiJson(url, {
        method: updating ? "PATCH" : "POST",
        body: JSON.stringify({
          name: testName.trim(),
          category: testCategory.trim() || "Custom",
          prompt: testPrompt,
          system_prompt: systemPrompt,
        }),
      });
      await refreshLabData();
      setSelectedTestId(saved.id);
      setStatusMessage(updating ? "Saved prompt changes." : "Test saved to your prompt library.");
    } catch (error) {
      setStatusMessage("Could not save test: " + error.message);
    } finally {
      setTestSaving(false);
    }
  }

  async function runTest(event) {
    event?.preventDefault();
    if (!currentModel || currentModel.type !== "llm" || !isLoaded || running || !testPrompt.trim()) return;

    setRunning(true);
    setRunError("");
    setStatusMessage("");
    setRunProgress({ stage: "starting", progress: 0, label: "Starting test" });
    setLiveResponse("");
    setLiveReasoning("");
    setLiveMetrics(null);
    setActiveRunId("");

    const controller = new AbortController();
    runAbortRef.current = controller;

    try {
      const response = await fetch("/api/lab/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          test_id: selectedTestId || null,
          test_name: testName.trim() || "Custom test",
          model: currentModel.id,
          prompt: testPrompt,
          system_prompt: systemPrompt,
          model_load_metrics: lastLoadInfo?.model_id === currentModel.id ? lastLoadInfo : null,
          temperature: Number(temperature),
          top_p: Number(topP),
          top_k: topK.trim() ? Number(topK) : null,
          min_p: minP.trim() ? Number(minP) : null,
          repeat_penalty: Number(repeatPenalty),
          max_output_tokens: Number(maxOutputTokens),
          reasoning,
        }),
        signal: controller.signal,
      });
      if (!response.ok) {
        let detail = await response.text();
        try { detail = JSON.parse(detail).detail || detail; } catch {}
        throw new Error(detail || "Test request failed.");
      }
      if (!response.body) throw new Error("The model server did not return a response stream.");

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      function processBlock(block) {
        const line = block.split(/\r?\n/).find((item) => item.startsWith("data:"));
        if (!line) return;
        const raw = line.slice(5).trim();
        if (!raw) return;
        const event = JSON.parse(raw);
        if (event.type === "progress") {
          setRunProgress(event);
        } else if (event.type === "delta") {
          setRunProgress((current) => current?.stage === "generating"
            ? current
            : { stage: "generating", progress: null, label: "Generating response" });
          setLiveResponse((current) => current + event.content);
        } else if (event.type === "reasoning") {
          setRunProgress((current) => current?.stage === "generating"
            ? current
            : { stage: "generating", progress: null, label: "Generating response" });
          setLiveReasoning((current) => current + event.content);
        } else if (event.type === "metrics") {
          setLiveMetrics(event.metrics || null);
        } else if (event.type === "run_saved") {
          setActiveRunId(event.run_id);
        } else if (event.type === "error") {
          setRunError(event.message || "The model reported an error.");
        } else if (event.type === "done") {
          if (event.error) setRunError(event.error);
          else setRunProgress({ stage: "complete", progress: 1, label: "Test complete" });
        }
      }

      while (true) {
        const { value, done } = await reader.read();
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
        const blocks = buffer.split(/\r?\n\r?\n/);
        buffer = blocks.pop() || "";
        for (const block of blocks) processBlock(block);
        if (done) break;
      }
      if (buffer.trim()) processBlock(buffer);
      await refreshLabData();
    } catch (error) {
      if (error.name !== "AbortError") setRunError(error.message);
      else setRunProgress({ stage: "stopped", progress: 0, label: "Test stopped" });
    } finally {
      runAbortRef.current = null;
      setRunning(false);
      await refreshLabData();
    }
  }

  function restoreRunSetup(run) {
    if (!run) return;
    setSelectedModel(run.model_key);
    setTestName(run.test_name || "Restored test");
    setTestCategory(tests.find((test) => test.id === run.test_id)?.category || "Restored");
    setTestPrompt(run.prompt || "");
    setSystemPrompt(run.system_prompt || "");
    setSelectedTestId(run.test_id || "");
    loadedTestIdRef.current = run.test_id || "";
    setTemperature(String(run.settings?.temperature ?? 0.7));
    setTopP(String(run.settings?.top_p ?? 1));
    setTopK(run.settings?.top_k == null ? "" : String(run.settings.top_k));
    setMinP(run.settings?.min_p == null ? "" : String(run.settings.min_p));
    setRepeatPenalty(String(run.settings?.repeat_penalty ?? 1));
    setMaxOutputTokens(String(run.settings?.max_output_tokens ?? 512));
    setReasoning(run.settings?.reasoning_requested || "auto");
    setLastLoadInfo(run.settings?.model_load_metrics
      ? { ...run.settings.model_load_metrics, model_id: run.model_key }
      : null);
    setActiveRunId("");
    setLiveResponse("");
    setLiveReasoning("");
    setLiveMetrics(null);
    setRunError("");
    setStatusMessage("Test setup restored from saved run. Load the selected model if necessary, then run it again.");
  }

  async function saveFeedback() {
    if (!activeRun || feedbackSaving) return;
    setFeedbackSaving(true);
    try {
      await apiJson("/api/lab/runs/" + encodeURIComponent(activeRun.id), {
        method: "PATCH",
        body: JSON.stringify({ rating: feedbackRating, notes: feedbackNotes }),
      });
      await refreshLabData();
      setStatusMessage("Evaluation saved.");
    } catch (error) {
      setStatusMessage("Could not save evaluation: " + error.message);
    } finally {
      setFeedbackSaving(false);
    }
  }

  function toggleCompare(runId) {
    setCompareIds((current) => current.includes(runId)
      ? current.filter((id) => id !== runId)
      : current.length < 4 ? [...current, runId] : current);
  }

  async function openConversation(conversationId) {
    if (chatSending) return;
    try {
      const data = await apiJson("/api/conversations/" + encodeURIComponent(conversationId));
      setActiveConversationId(data.conversation.id);
      setMessages((data.messages || []).map((item) => ({
        id: item.id,
        role: item.role,
        content: item.content,
        reasoning: item.reasoning || "",
        metrics: item.metrics,
        tool_calls: item.metrics?.tool_calls || [],
      })));
      setTab("chat");
    } catch (error) {
      setChatError("Could not open conversation: " + error.message);
    }
  }

  async function renameConversation(item) {
    if (chatSending) return;
    const title = window.prompt("Rename conversation", item.title);
    if (title === null) return;
    if (!title.trim()) {
      setChatError("Conversation title cannot be empty.");
      return;
    }
    try {
      await apiJson("/api/conversations/" + encodeURIComponent(item.id), {
        method: "PATCH",
        body: JSON.stringify({ title: title.trim() }),
      });
      await refreshConversations(conversationSearch);
      setChatError("Conversation renamed.");
    } catch (error) {
      setChatError("Could not rename conversation: " + error.message);
    }
  }

  async function deleteConversation(item) {
    if (chatSending) return;
    if (!window.confirm("Delete \"" + item.title + "\" and all of its messages? This cannot be undone.")) return;
    try {
      await apiJson("/api/conversations/" + encodeURIComponent(item.id), { method: "DELETE" });
      if (activeConversationId === item.id) {
        setActiveConversationId(null);
        setMessages([]);
      }
      await refreshConversations(conversationSearch);
      setChatError("Conversation deleted.");
    } catch (error) {
      setChatError("Could not delete conversation: " + error.message);
    }
  }

  async function exportConversation(item) {
    try {
      const data = await apiJson("/api/conversations/" + encodeURIComponent(item.id));
      const payload = {
        exported_at: new Date().toISOString(),
        conversation: data.conversation,
        messages: data.messages,
      };
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
      const url = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      const safeTitle = String(item.title || "conversation")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "") || "conversation";
      anchor.href = url;
      anchor.download = safeTitle + ".json";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => window.URL.revokeObjectURL(url), 1000);
      setChatError("Conversation export prepared.");
    } catch (error) {
      setChatError("Could not export conversation: " + error.message);
    }
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      setChatError("Copied to clipboard.");
      setStatusMessage("Copied to clipboard.");
    } catch {
      setChatError("Clipboard access was blocked by the browser.");
      setStatusMessage("Clipboard access was blocked by the browser.");
    }
  }

  async function pasteChatText() {
    try {
      const clipboardText = await navigator.clipboard.readText();
      if (clipboardText) {
        const input = chatInputRef.current;
        const start = input?.selectionStart ?? chatDraft.length;
        const end = input?.selectionEnd ?? chatDraft.length;
        setChatDraft(chatDraft.slice(0, start) + clipboardText + chatDraft.slice(end));
        requestAnimationFrame(() => {
          input?.focus();
          input?.setSelectionRange(start + clipboardText.length, start + clipboardText.length);
        });
      }
      setChatError(clipboardText ? "Pasted from clipboard." : "Clipboard is empty.");
    } catch {
      setChatError("Clipboard access was blocked by the browser. Use the normal keyboard paste shortcut instead.");
    }
  }

  function updateChatMessage(id, changes) {
    setMessages((current) => current.map((item) => item.id === id ? { ...item, ...changes } : item));
  }

  async function sendChatMessage(event) {
    event?.preventDefault();
    const content = chatDraft.trim();
    if (!content || !loadedModels.length || chatSending) return;
    const chatModel = selectedModel && loadedModels.some((item) => item.id === selectedModel)
      ? selectedModel : loadedModels[0].id;
    const userMessage = { id: "user-" + Date.now(), role: "user", content };
    const assistantMessage = { id: "assistant-" + Date.now(), role: "assistant", content: "", reasoning: "", metrics: null, tool_calls: [] };
    const previousMessages = messages;
    setMessages([...previousMessages, userMessage, assistantMessage]);
    setChatDraft("");
    setChatSending(true);
    setChatError("");

    const controller = new AbortController();
    chatAbortRef.current = controller;
    let targetConversationId = activeConversationId;
    let answer = "";
    let thought = "";
    let metrics = null;
    let toolCalls = [];

    try {
      if (!targetConversationId) {
        const created = await apiJson("/api/conversations", {
          method: "POST",
          body: JSON.stringify({ title: "New conversation" }),
        });
        targetConversationId = created.id;
        setActiveConversationId(created.id);
      }
      await apiJson("/api/conversations/" + encodeURIComponent(targetConversationId) + "/messages", {
        method: "POST",
        body: JSON.stringify({ role: "user", content }),
      });

      const response = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: chatModel,
          conversation_id: targetConversationId,
          messages: [...previousMessages, userMessage].map(({ role, content: text }) => ({ role, content: text })),
          settings: modelProfiles[chatModel]?.generation_settings || DEFAULT_MODEL_GENERATION_SETTINGS,
        }),
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(await response.text());
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      function processBlock(block) {
        const line = block.split(/\r?\n/).find((item) => item.startsWith("data:"));
        if (!line) return;
        const event = JSON.parse(line.slice(5).trim());
        if (event.type === "delta") {
          answer += event.content || "";
          updateChatMessage(assistantMessage.id, { content: answer });
        } else if (event.type === "reasoning") {
          thought += event.content || "";
          updateChatMessage(assistantMessage.id, { reasoning: thought });
        } else if (event.type === "tool_call") {
          const call = event.call;
          const existing = toolCalls.findIndex((item) => item.call_id === call.call_id);
          if (existing >= 0) toolCalls = toolCalls.map((item, index) => index === existing ? call : item);
          else toolCalls = [...toolCalls, call];
          updateChatMessage(assistantMessage.id, { tool_calls: toolCalls });
        } else if (event.type === "metrics") {
          metrics = { ...event.metrics, tool_calls: toolCalls };
          updateChatMessage(assistantMessage.id, { metrics });
        } else if (event.type === "error") {
          throw new Error(event.message || "Model server error.");
        }
      }
      while (true) {
        const { value, done } = await reader.read();
        buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
        const blocks = buffer.split(/\r?\n\r?\n/);
        buffer = blocks.pop() || "";
        blocks.forEach(processBlock);
        if (done) break;
      }
      if (buffer.trim()) processBlock(buffer);
    } catch (error) {
      if (toolCalls.length) {
        toolCalls = toolCalls.map((call) => call.status === "running"
          ? { ...call, status: "interrupted", reason: call.reason || "The response ended before this tool call returned." }
          : call);
        updateChatMessage(assistantMessage.id, { tool_calls: toolCalls });
      }
      if (error.name !== "AbortError") setChatError(error.message);
    } finally {
      if (targetConversationId && (answer || thought || toolCalls.length)) {
        try {
          await apiJson("/api/conversations/" + encodeURIComponent(targetConversationId) + "/messages", {
            method: "POST",
            body: JSON.stringify({
              role: "assistant",
              content: answer || "(No visible response)",
              reasoning: thought,
              metrics: metrics ? { ...metrics, tool_calls: toolCalls } : { tool_calls: toolCalls },
            }),
          });
          await refreshConversations(conversationSearch);
        } catch (error) {
          setChatError("Response could not be saved: " + error.message);
        }
      }
      chatAbortRef.current = null;
      setChatSending(false);
      chatInputRef.current?.focus();
    }
  }

  function newConversation() {
    if (chatSending) return;
    setActiveConversationId(null);
    setMessages([]);
    setChatDraft("");
  }

  const nativeAvailable = connection.api_mode === "lm_studio_native";
  const supportedReasoning = currentModel?.reasoning?.allowed_options || [];
  const profileReasoningOptions = currentModel?.reasoning?.allowed_options?.length
    ? currentModel.reasoning.allowed_options : ["off", "low", "medium", "high", "on"];
  const runCanStart = Boolean(currentModel && currentModel.type === "llm" && isLoaded && !running && testPrompt.trim());

  return (
    <div className="workspace-shell">
      <aside className="workspace-sidebar">
        <div className="brand">
          <div className="brand-mark">◈</div>
          <div><strong>LOCAL AI</strong><span>WORKSPACE</span></div>
        </div>
        <div className="primary-nav">
          <button className={tab === "models" ? "active" : ""} type="button" onClick={() => setTab("models")}>
            <span>◉</span> Models
          </button>
          <button className={tab === "lab" ? "active" : ""} type="button" onClick={() => setTab("lab")}>
            <span>◫</span> Model Lab
          </button>
          <button className={tab === "chat" ? "active" : ""} type="button" onClick={() => setTab("chat")}>
            <span>▤</span> Chat
          </button>
        </div>

        <div className="sidebar-section-head">
          <span>{tab !== "chat" ? "LOCAL MODEL LIBRARY" : "CONVERSATIONS"}</span>
          {tab !== "chat" && <button type="button" onClick={() => { refreshConnection(); refreshModelProfiles(); }} title="Refresh models" disabled={connectionRefreshing}>↻</button>}
          {tab === "chat" && <button type="button" onClick={newConversation} title="New conversation">＋</button>}
        </div>

        {tab !== "chat" ? (
          <div className="sidebar-model-list">
            {connection.models.map((item) => (
              <button
                key={item.id}
                type="button"
                className={"sidebar-model" + (selectedModel === item.id ? " active" : "")}
                onClick={() => setSelectedModel(item.id)}
              >
                <span className="model-dot" />
                <span className="sidebar-model-text">
                  <strong>{item.name}</strong>
                  <small>{item.parameters || (item.quantization ? formatQuantization(item.quantization) : item.type)}</small>
                </span>
                <span className={"mini-state" + (item.is_loaded ? " loaded" : "")} />
              </button>
            ))}
            {!connection.models.length && (
              <p className="sidebar-empty">{connection.connected ? "No models found." : "Model server unavailable."}</p>
            )}
          </div>
        ) : (
          <div className="conversation-history">
            <input
              className="conversation-search"
              type="search"
              value={conversationSearch}
              onChange={(event) => setConversationSearch(event.target.value)}
              placeholder="Search conversations…"
              aria-label="Search conversations by title or message"
              disabled={chatSending}
            />
            {conversations.map((item) => (
              <div className="conversation-row" key={item.id}>
                <button
                  type="button"
                  className={"conversation-item" + (activeConversationId === item.id ? " active" : "")}
                  onClick={() => openConversation(item.id)}
                  disabled={chatSending}
                  title={item.title}
                >{item.title}</button>
                <div className="conversation-actions">
                  <button className="conversation-action" type="button" onClick={() => renameConversation(item)} disabled={chatSending} title="Rename conversation" aria-label={"Rename " + item.title}>✎</button>
                  <button className="conversation-action" type="button" onClick={() => exportConversation(item)} title="Export conversation as JSON" aria-label={"Export " + item.title}>↓</button>
                  <button className="conversation-action danger" type="button" onClick={() => deleteConversation(item)} disabled={chatSending} title="Delete conversation" aria-label={"Delete " + item.title}>×</button>
                </div>
              </div>
            ))}
            {!conversations.length && (
              <p className="sidebar-empty">{conversationSearch.trim() ? "No matching conversations." : "No saved conversations yet."}</p>
            )}
          </div>
        )}

        <div className="sidebar-runtime">
          <div className={"runtime-dot" + (connection.connected ? " online" : "")} />
          <div><strong>{connection.connected ? "Runtime connected" : "Runtime offline"}</strong><small>{connection.api_mode === "lm_studio_native" ? "LM Studio native API" : connection.api_mode === "openai_compatible" ? "OpenAI-compatible API" : "Not connected"}</small></div>
        </div>
      </aside>

      <main className="workspace-main">
        <header className="workspace-topbar">
          <div>
            <div className="topbar-kicker">LOCAL AI WORKSPACE</div>
            <h1>{tab === "models" ? "Models" : tab === "lab" ? "Model Lab" : "Chat"}</h1>
          </div>
          <div className="topbar-right">
            <span className={"connection-pill" + (connection.connected ? " online" : "")}>
              <i />{connection.connected ? "Connected" : "Disconnected"}
            </span>
            <button className="icon-button" type="button" onClick={() => { refreshConnection(); refreshLabData(); refreshModelProfiles(); refreshConversations(conversationSearch); }} title="Refresh workspace" disabled={connectionRefreshing}>↻</button>
          </div>
        </header>

        {tab === "models" ? (
          <div className="models-page">
            <div className="models-intro">
              <div>
                <div className="eyebrow">MODEL CONTROL CENTER</div>
                <h2>Model library and profiles</h2>
                <p>Choose local models, configure how each one loads, and keep its generation settings with it.</p>
              </div>
              <div className="models-count">{connection.models.length} models detected</div>
            </div>

            {!connection.connected && (
              <div className="notice error">
                <strong>Model server is not reachable.</strong>
                <span>Start the current LM Studio server externally, then refresh the workspace.</span>
                {connection.message && <small>{connection.message}</small>}
              </div>
            )}

            <div className="models-grid">
              <section className="models-inventory panel">
                <div className="section-heading">
                  <div>
                    <div className="eyebrow">LOCAL LIBRARY</div>
                    <h2>Selected model</h2>
                    <p>Model files remain in the runtime's existing library. Workspace stores only settings and metadata.</p>
                  </div>
                </div>
                <div className="form-field">
                  <label htmlFor="models-picker">Model</label>
                  <select id="models-picker" value={selectedModel} onChange={(event) => setSelectedModel(event.target.value)}>
                    <option value="">Choose a model…</option>
                    {connection.models.map((item) => (
                      <option key={item.id} value={item.id}>{item.name} {item.is_loaded ? "· Loaded" : ""}</option>
                    ))}
                  </select>
                </div>
                {currentModel ? (
                  <>
                    <ModelMeta model={currentModel} />
                    <div className="model-detail-line">
                      <span>{currentModel.publisher || "Local model"}</span>
                      <span>Maximum context: {currentModel.max_context_length?.toLocaleString() || "Unknown"}</span>
                      <ModelStatus loaded={isLoaded} />
                    </div>
                    {connection.system_memory && (
                      <div className="system-memory-summary">
                        Available RAM: <strong>{connection.system_memory.available_gb} GB</strong>
                        <span>of {connection.system_memory.total_gb} GB total · {connection.system_memory.used_percent}% used</span>
                      </div>
                    )}
                    {currentModel.size_bytes && (
                      <p className="model-memory-note">Model files: {formatBytes(currentModel.size_bytes)}. Runtime memory use also depends on context cache and loader settings.</p>
                    )}
                    {currentModel.capabilities?.vision && <span className="capability-tag">Vision capable</span>}
                    {currentModel.capabilities?.trained_for_tool_use && <span className="capability-tag">Tool-use trained</span>}
                    {currentModel.reasoning?.allowed_options?.length > 0 && <span className="capability-tag">Reasoning controls available</span>}
                    {currentModel.loaded_instances?.length > 0 && (
                      <div className="loaded-config">
                        {currentModel.loaded_instances.map((instance) => (
                          <span key={instance.id}>Instance {instance.id} · Context {instance.config?.context_length?.toLocaleString() || "unspecified"}</span>
                        ))}
                      </div>
                    )}
                    {lastLoadInfo?.model_id === currentModel.id && lastLoadInfo.load_time_seconds != null && (
                      <p className="load-result-note">
                        Last load: {lastLoadInfo.load_time_seconds.toFixed(2)} s
                        {lastLoadInfo.resource_metrics?.system_ram_increase_gb != null
                          ? " · RAM change: " + (lastLoadInfo.resource_metrics.system_ram_increase_gb >= 0 ? "+" : "") + lastLoadInfo.resource_metrics.system_ram_increase_gb.toFixed(2) + " GB"
                          : ""}
                      </p>
                    )}
                    <div className="models-model-actions">
                      {isLoaded ? (
                        <button className="button secondary" type="button" onClick={unloadSelectedModel} disabled={modelBusy || !nativeAvailable}>
                          {modelBusy ? "Working…" : "Unload model"}
                        </button>
                      ) : (
                        <button className="button primary" type="button" onClick={loadSelectedModel} disabled={modelBusy || !nativeAvailable}>
                          {modelBusy ? "Loading…" : "Load model"}
                        </button>
                      )}
                      {!nativeAvailable && <span>Load/unload controls require the runtime's native API.</span>}
                      {isLoaded && (
                        <button className="button secondary" type="button" onClick={captureLoadedLoadSettings}>
                          Copy active load settings
                        </button>
                      )}
                    </div>
                    <p className="inline-hint">The current profile draft is used when loading. Save model settings to keep those values after closing Workspace.</p>
                  </>
                ) : (
                  <div className="empty-state">No models are available from the connected runtime.</div>
                )}
              </section>

              <section className="model-profile-panel panel">
                <div className="section-heading">
                  <div>
                    <div className="eyebrow">PER-MODEL CONFIGURATION</div>
                    <h2>{currentModel?.name || "Model settings"}</h2>
                    <p>Saved by model identifier and reused by Chat. Model Lab loads the same values as its defaults.</p>
                  </div>
                  <span className="model-count">{currentModel && modelProfiles[currentModel.id] ? "Saved profile" : "Workspace defaults"}</span>
                </div>

                {profileDraft && currentModel ? (
                  <>
                    <div className="models-settings-section">
                      <div className="settings-heading">LOAD CONFIGURATION</div>
                      <div className="model-settings-grid">
                        <div className="form-field">
                          <label htmlFor="profile-context">Context length</label>
                          <input id="profile-context" type="number" min="256" max={currentModel.max_context_length || 1048576}
                            value={profileDraft.load_settings.context_length}
                            onChange={(event) => updateProfileSetting("load_settings", "context_length", optionalNumber(event.target.value) ?? "")} />
                          <small>Token context allocated when loading.</small>
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-batch">Evaluation batch size</label>
                          <input id="profile-batch" type="number" min="1" max="8192"
                            value={profileDraft.load_settings.eval_batch_size ?? ""}
                            onChange={(event) => updateProfileSetting("load_settings", "eval_batch_size", optionalNumber(event.target.value))} placeholder="Runtime default" />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-experts">Active experts (MoE)</label>
                          <input id="profile-experts" type="number" min="1" max="4096"
                            value={profileDraft.load_settings.num_experts ?? ""}
                            onChange={(event) => updateProfileSetting("load_settings", "num_experts", optionalNumber(event.target.value))} placeholder="Runtime default" />
                          <small>Only applies where model and runtime support it.</small>
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-flash">Flash Attention</label>
                          <select id="profile-flash" value={profileDraft.load_settings.flash_attention == null ? "default" : profileDraft.load_settings.flash_attention ? "true" : "false"}
                            onChange={(event) => updateProfileSetting("load_settings", "flash_attention", event.target.value === "default" ? null : event.target.value === "true")}>
                            <option value="default">Runtime default</option><option value="true">Enabled</option><option value="false">Disabled</option>
                          </select>
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-kv">KV cache offload</label>
                          <select id="profile-kv" value={profileDraft.load_settings.offload_kv_cache_to_gpu == null ? "default" : profileDraft.load_settings.offload_kv_cache_to_gpu ? "true" : "false"}
                            onChange={(event) => updateProfileSetting("load_settings", "offload_kv_cache_to_gpu", event.target.value === "default" ? null : event.target.value === "true")}>
                            <option value="default">Runtime default</option><option value="true">Offload to GPU</option><option value="false">Keep on CPU</option>
                          </select>
                        </div>
                      </div>
                    </div>

                    <div className="models-settings-section">
                      <div className="settings-heading">GENERATION AND CHAT DEFAULTS</div>
                      <div className="form-field">
                        <label htmlFor="profile-system">System prompt</label>
                        <textarea id="profile-system" rows={3} value={profileDraft.generation_settings.system_prompt}
                          onChange={(event) => updateProfileSetting("generation_settings", "system_prompt", event.target.value)}
                          placeholder="Optional instructions for this model in Chat." />
                      </div>
                      <div className="model-settings-grid">
                        <div className="form-field">
                          <label htmlFor="profile-temperature">Temperature</label>
                          <input id="profile-temperature" type="number" min="0" max="1" step="0.05" value={profileDraft.generation_settings.temperature}
                            onChange={(event) => updateProfileSetting("generation_settings", "temperature", event.target.value)} />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-top-p">Top-p</label>
                          <input id="profile-top-p" type="number" min="0" max="1" step="0.05" value={profileDraft.generation_settings.top_p}
                            onChange={(event) => updateProfileSetting("generation_settings", "top_p", event.target.value)} />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-top-k">Top-k</label>
                          <input id="profile-top-k" type="number" min="1" max="1000" value={profileDraft.generation_settings.top_k ?? ""}
                            onChange={(event) => updateProfileSetting("generation_settings", "top_k", optionalNumber(event.target.value))} placeholder="Runtime default" />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-min-p">Min-p</label>
                          <input id="profile-min-p" type="number" min="0" max="1" step="0.01" value={profileDraft.generation_settings.min_p ?? ""}
                            onChange={(event) => updateProfileSetting("generation_settings", "min_p", optionalNumber(event.target.value))} placeholder="Runtime default" />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-repeat">Repeat penalty</label>
                          <input id="profile-repeat" type="number" min="0.5" max="2" step="0.05" value={profileDraft.generation_settings.repeat_penalty}
                            onChange={(event) => updateProfileSetting("generation_settings", "repeat_penalty", event.target.value)} />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-output">Maximum response tokens</label>
                          <input id="profile-output" type="number" min="1" max="32768" value={profileDraft.generation_settings.max_output_tokens}
                            onChange={(event) => updateProfileSetting("generation_settings", "max_output_tokens", event.target.value)} />
                        </div>
                        <div className="form-field">
                          <label htmlFor="profile-reasoning">Reasoning mode</label>
                          <select id="profile-reasoning" value={profileDraft.generation_settings.reasoning}
                            onChange={(event) => updateProfileSetting("generation_settings", "reasoning", event.target.value)}>
                            <option value="auto">Automatic</option>
                            {profileDraft.generation_settings.reasoning !== "auto"
                              && !profileReasoningOptions.includes(profileDraft.generation_settings.reasoning)
                              && <option value={profileDraft.generation_settings.reasoning}>Imported: {profileDraft.generation_settings.reasoning}</option>}
                            {profileReasoningOptions.map((option) => <option key={option} value={option}>{option[0].toUpperCase() + option.slice(1)}</option>)}
                          </select>
                          <small>Runtime/model dependent; not a numeric reasoning budget.</small>
                        </div>
                      </div>
                    </div>

                    {connection.api_mode === "openai_compatible" && (
                      <div className="notice model-support-note">
                        Compatibility mode only supports a subset of these controls. Advanced sampler and reasoning settings may be ignored by the runtime.
                      </div>
                    )}
                    <div className="model-profile-actions">
                      <button className="button primary" type="button" onClick={saveModelProfile} disabled={profileSaving || !currentModel}>
                        {profileSaving ? "Saving…" : "Save model settings"}
                      </button>
                      <button className="button secondary" type="button" onClick={resetModelProfile} disabled={profileSaving || !modelProfiles[currentModel.id]}>
                        Reset to defaults
                      </button>
                      <button className="button secondary" type="button" onClick={exportModelProfile}>Export profile</button>
                      <label className="button secondary import-profile-button" htmlFor="import-model-profile">Import profile</label>
                      <input id="import-model-profile" className="profile-file-input" type="file" accept=".json,application/json" onChange={importModelProfile} />
                    </div>
                  </>
                ) : (
                  <div className="empty-state">Select a model to configure its profile.</div>
                )}
              </section>
            </div>

            <section className="models-runtime-panel panel">
              <div className="section-heading">
                <div>
                  <div className="eyebrow">RUNTIME CONTROLS</div>
                  <h2>Model server</h2>
                  <p>{connection.api_mode === "lm_studio_native" ? "Connected through LM Studio's native model API." : connection.api_mode === "openai_compatible" ? "Connected through an OpenAI-compatible API." : "No model runtime is currently connected."}</p>
                </div>
                <button className="button secondary" type="button" onClick={() => { refreshConnection(); refreshModelProfiles(); }} disabled={connectionRefreshing}>{connectionRefreshing ? "Refreshing…" : "Refresh library"}</button>
              </div>
              <div className="models-runtime-line">
                <span className={"runtime-dot" + (connection.connected ? " online" : "")} />
                <strong>{connection.connected ? "Server reachable" : "Server unavailable"}</strong>
                <span>{connection.base_url || "http://127.0.0.1:1234"}</span>
                <span>{loadedModels.length} loaded LLM(s)</span>
              </div>
              <p className="inline-hint">Starting or stopping the server is runtime-specific and is not exposed by the current model HTTP API. For this stage, start LM Studio's server externally. Server lifecycle controls belong to the Stage 2 runtime integration; this change does not migrate or replace LM Studio.</p>
              {statusMessage && <p className="status-message">{statusMessage}</p>}
            </section>
          </div>
        ) : tab === "lab" ? (
          <div className="lab-page">
            {!connection.connected && (
              <div className="notice error">
                <strong>LM Studio is not reachable.</strong>
                <span>Start the Model Server in LM Studio, then refresh the workspace.</span>
                {connection.message && <small>{connection.message}</small>}
              </div>
            )}
            {connection.connected && !nativeAvailable && (
              <div className="notice">
                <strong>Basic compatibility mode.</strong>
                <span>Chat and simple tests work, but model loading, detailed prompt metrics, and native reasoning streams require LM Studio's native API.</span>
              </div>
            )}

            <section className="panel lab-model-shortcut">
              <div className="section-heading">
                <div>
                  <div className="eyebrow">MODEL SELECTION</div>
                  <h2>{currentModel?.name || "No model selected"}</h2>
                  <p>Model discovery, load/unload, and persistent per-model settings are managed from the Models area.</p>
                </div>
                <button className="button secondary" type="button" onClick={() => setTab("models")}>Open Models</button>
              </div>
              <div className="model-detail-line">
                {currentModel ? <><span>{currentModel.parameters || "Local model"}</span><span>{currentModel.is_loaded ? "Loaded" : "Not loaded"}</span></> : <span>Select a model from the Models area.</span>}
              </div>
            </section>

            <div className="lab-grid">
              <section className="test-setup panel">
                <div className="section-heading">
                  <div>
                    <div className="eyebrow">REPEATABLE TESTS</div>
                    <h2>Test setup</h2>
                    <p>Use the same prompt and settings across models for a fair comparison.</p>
                  </div>
                </div>
                <div className="form-field">
                  <label htmlFor="test-picker">Prompt library</label>
                  <div className="test-picker-row">
                    <select id="test-picker" value={selectedTestId} onChange={(event) => setSelectedTestId(event.target.value)}>
                      {tests.map((test) => <option key={test.id} value={test.id}>{test.category} · {test.name}</option>)}
                    </select>
                    <button className="button secondary" type="button" onClick={deleteSelectedTest} disabled={!selectedTestId || tests.find((test) => test.id === selectedTestId)?.is_builtin}>
                      Delete
                    </button>
                  </div>
                </div>
                <div className="form-field">
                  <label htmlFor="test-name">Test name</label>
                  <input id="test-name" value={testName} onChange={(event) => setTestName(event.target.value)} maxLength={80} />
                </div>
                <div className="form-field">
                  <label htmlFor="test-prompt">User prompt</label>
                  <textarea id="test-prompt" value={testPrompt} onChange={(event) => setTestPrompt(event.target.value)} rows={6} />
                </div>
                <div className="form-field">
                  <label htmlFor="system-prompt">System prompt <span className="optional">Optional</span></label>
                  <textarea id="system-prompt" value={systemPrompt} onChange={(event) => setSystemPrompt(event.target.value)} rows={3} placeholder="No system prompt" />
                </div>

                <div className="settings-heading">GENERATION SETTINGS</div>
                <div className="settings-grid">
                  <div className="form-field">
                    <label htmlFor="temperature">Temperature</label>
                    <input id="temperature" type="number" min="0" max="1" step="0.05" value={temperature} onChange={(event) => setTemperature(event.target.value)} required />
                  </div>
                  <div className="form-field">
                    <label htmlFor="top-p">Top-p</label>
                    <input id="top-p" type="number" min="0" max="1" step="0.05" value={topP} onChange={(event) => setTopP(event.target.value)} required />
                  </div>
                  <div className="form-field">
                    <label htmlFor="top-k">Top-k <span className="optional">Optional</span></label>
                    <input id="top-k" type="number" min="1" max="1000" step="1" value={topK} onChange={(event) => setTopK(event.target.value)} placeholder="Runtime default" disabled={!nativeAvailable} />
                  </div>
                  <div className="form-field">
                    <label htmlFor="min-p">Min-p <span className="optional">Optional</span></label>
                    <input id="min-p" type="number" min="0" max="1" step="0.01" value={minP} onChange={(event) => setMinP(event.target.value)} placeholder="Runtime default" disabled={!nativeAvailable} />
                  </div>
                  <div className="form-field">
                    <label htmlFor="repeat-penalty">Repeat penalty</label>
                    <input id="repeat-penalty" type="number" min="0.5" max="2" step="0.05" value={repeatPenalty} onChange={(event) => setRepeatPenalty(event.target.value)} disabled={!nativeAvailable} required />
                  </div>
                  <div className="form-field">
                    <label htmlFor="max-output">Maximum output tokens</label>
                    <input id="max-output" type="number" min="1" max="32768" value={maxOutputTokens} onChange={(event) => setMaxOutputTokens(event.target.value)} required />
                  </div>
                  <div className="form-field">
                    <label htmlFor="reasoning-mode">Reasoning mode</label>
                    <select id="reasoning-mode" value={reasoning} onChange={(event) => setReasoning(event.target.value)} disabled={!nativeAvailable}>
                      <option value="auto">Automatic</option>
                      {reasoning !== "auto" && !supportedReasoning.includes(reasoning) && (
                        <option value={reasoning}>Saved: {reasoning}</option>
                      )}
                      {supportedReasoning.map((option) => (
                        <option value={option} key={option}>{option[0].toUpperCase() + option.slice(1)}</option>
                      ))}
                    </select>
                    {!nativeAvailable && <small>Requires native LM Studio API.</small>}
                  </div>
                </div>
                {!nativeAvailable && <p className="inline-hint">Top-k, min-p and repeat penalty are only sent through the native LM Studio API.</p>}

                <div className="test-actions">
                  <div className="save-test-controls">
                    <input value={testCategory} onChange={(event) => setTestCategory(event.target.value)} maxLength={40} aria-label="Test category" placeholder="Category" />
                    <button className="button secondary" type="button" onClick={saveCustomTest} disabled={!testName.trim() || !testPrompt.trim() || testSaving}>
                      {testSaving ? "Saving…" : tests.some((test) => test.id === selectedTestId && !test.is_builtin) ? "Save changes" : "Save as test"}
                    </button>
                  </div>
                  <button className="button primary run-button" type="button" onClick={runTest} disabled={!runCanStart}>
                    {running ? "Running test…" : "Run test"}
                  </button>
                </div>
                {!currentModel && <p className="inline-hint">Select a local model to begin.</p>}
                {currentModel && currentModel.type !== "llm" && <p className="inline-hint">This model type cannot be tested with text prompts. Choose an LLM instead.</p>}
                {currentModel && currentModel.type === "llm" && !isLoaded && <p className="inline-hint">Load this model before running a test.</p>}
                {statusMessage && <p className="status-message">{statusMessage}</p>}
              </section>

              <section className="test-result panel">
                <div className="section-heading">
                  <div>
                    <div className="eyebrow">LIVE OUTPUT</div>
                    <h2>Test result</h2>
                    <p>{currentModel?.name || "No model selected"} · {testName || "No test selected"}</p>
                  </div>
                  {(liveResponse || activeRun?.response_text) && (
                    <div className="result-actions">
                      <button className="copy-button" type="button" onClick={() => copyText(liveResponse || activeRun?.response_text || "")}>Copy response</button>
                      {activeRun && <button className="button secondary" type="button" onClick={() => restoreRunSetup(activeRun)}>Restore setup</button>}
                    </div>
                  )}
                  {running && <span className="running-indicator"><i /> Running</span>}
                </div>
                {runProgress && (
                  <div className="progress-block">
                    <div className="progress-label"><span>{runProgress.label}</span>{runProgress.progress != null ? <span>{Math.round(runProgress.progress * 100)}%</span> : null}</div>
                    {runProgress.progress != null && <div className="progress-track"><div style={{ width: Math.max(0, Math.min(100, runProgress.progress * 100)) + "%" }} /></div>}
                  </div>
                )}
                {runError && <div className="notice error">{runError}</div>}
                <div className="result-text">
                  {liveResponse || (running && !liveReasoning ? "Waiting for the model…" : "") || (activeRun?.response_text || "")}
                  {!liveResponse && !running && !activeRun && !runError && <span className="placeholder-text">Run a test to see the model's answer here.</span>}
                </div>
                {(liveReasoning || activeRun?.reasoning_text) && (
                  <ReasoningPanel text={liveReasoning || activeRun?.reasoning_text} />
                )}
                {liveMetrics && <ResponseMetrics metrics={liveMetrics} />}
                {activeRun && !liveMetrics && <ResponseMetrics metrics={activeRun.metrics} />}
                {running && (
                  <button className="button stop-button" type="button" onClick={() => runAbortRef.current?.abort()}>
                    Stop test
                  </button>
                )}
                {activeRun && (
                  <div className="evaluation-box">
                    <div className="settings-heading">YOUR QUALITY EVALUATION</div>
                    <div className="rating-row">
                      <span>Quality</span>
                      {[1, 2, 3, 4, 5].map((value) => (
                        <button key={value} type="button" className={feedbackRating === value ? "rating active" : "rating"} onClick={() => setFeedbackRating(value)}>{value}</button>
                      ))}
                      <span className="rating-caption">1 = poor · 5 = excellent</span>
                    </div>
                    <textarea value={feedbackNotes} onChange={(event) => setFeedbackNotes(event.target.value)} rows={2} placeholder="Notes: accuracy, instruction following, style, mistakes…" />
                    <button className="button secondary" type="button" onClick={saveFeedback} disabled={feedbackSaving}>
                      {feedbackSaving ? "Saving…" : "Save evaluation"}
                    </button>
                  </div>
                )}
              </section>
            </div>

            <section className="run-history panel">
              <div className="section-heading">
                <div>
                  <div className="eyebrow">SAVED RESULTS</div>
                  <h2>Test history</h2>
                  <p>Each run preserves its prompt, model, settings, reasoning, response, and metrics.</p>
                </div>
                <div className="history-actions">
                  <span>{runs.length} runs saved</span>
                  {compareIds.length > 0 && <button className="button secondary" type="button" onClick={() => setCompareIds([])}>Clear comparison</button>}
                </div>
              </div>
              {compareIds.length > 1 && (
                <div className="comparison-section">
                  <div className="comparison-title">Side-by-side comparison ({compareIds.length})</div>
                  <div className="comparison-grid">
                    {selectedComparisons.map((run) => (
                      <article className="comparison-card" key={run.id}>
                        <strong>{run.model_name}</strong>
                        <span>{run.test_name} · {run.rating ? run.rating + "/5" : "Not rated"}</span>
                        <div className="comparison-prompt"><strong>Prompt</strong>{run.prompt}</div>
                        <div className="comparison-settings">
                          {run.settings?.model_parameters || "—"} · {formatQuantization(run.settings?.model_quantization)} · Context {run.settings?.context_length?.toLocaleString?.() || "—"}<br />
                          Temp {run.settings?.temperature ?? "—"} · Top-p {run.settings?.top_p ?? "—"} · Top-k {run.settings?.top_k ?? "Default"} · Min-p {run.settings?.min_p ?? "Default"} · Repeat {run.settings?.repeat_penalty ?? "—"} · Max {run.settings?.max_output_tokens ?? "—"} · Reasoning {run.settings?.reasoning_requested || run.settings?.reasoning_default || "Automatic"}<br />
                          Model load: {run.settings?.model_load_metrics?.load_time_seconds == null
                            ? "Not measured in workspace"
                            : run.settings.model_load_metrics.load_time_seconds.toFixed(2) + " s"} · RAM change: {run.settings?.model_load_metrics?.resource_metrics?.system_ram_increase_gb == null
                            ? "—"
                            : (run.settings.model_load_metrics.resource_metrics.system_ram_increase_gb >= 0 ? "+" : "") + run.settings.model_load_metrics.resource_metrics.system_ram_increase_gb.toFixed(2) + " GB"}
                        </div>
                        <p>{run.response_text || "(No response text)"}</p>
                        <ReasoningPanel text={run.reasoning_text} />
                        <ResponseMetrics metrics={run.metrics} compact />
                      </article>
                    ))}
                  </div>
                </div>
              )}
              <div className="run-list">
                {runs.map((run) => (
                  <RunCard
                    key={run.id}
                    run={run}
                    active={run.id === activeRunId}
                    comparing={compareIds.includes(run.id)}
                    onOpen={() => {
                      setActiveRunId(run.id);
                      setLiveResponse("");
                      setLiveReasoning("");
                      setLiveMetrics(null);
                    }}
                    onCompare={() => toggleCompare(run.id)}
                  />
                ))}
                {!runs.length && <div className="empty-state">No test runs saved yet. Run your first prompt above.</div>}
              </div>
              <p className="comparison-hint">Select Compare on two or more runs to compare their answers and measurements. Runs are performed one at a time to avoid competing for your system memory.</p>
            </section>
          </div>
        ) : (
          <div className="chat-page">
            <div className="chat-top-controls">
              <div className="chat-model-select">
                <label htmlFor="chat-model">Loaded model</label>
                <select
                  id="chat-model"
                  value={loadedModels.some((item) => item.id === selectedModel) ? selectedModel : (loadedModels[0]?.id || "")}
                  onChange={(event) => setSelectedModel(event.target.value)}
                  disabled={!loadedModels.length || chatSending}
                >
                  {!loadedModels.length && <option value="">No loaded models</option>}
                  {loadedModels.map((item) => <option value={item.id} key={item.id}>{item.name}</option>)}
                </select>
                {connection.api_mode === "lm_studio_native" ? (
                  <span className="chat-integrations-note">
                    {connection.integrations?.length
                      ? connection.integrations.length + " LM Studio MCP integration(s) available"
                      : "No MCP servers registered in LM Studio"}
                  </span>
                ) : (
                  <span className="chat-integrations-note">MCP integrations require LM Studio's native API.</span>
                )}
              </div>
              <button className="button secondary" type="button" onClick={newConversation} disabled={chatSending}>New conversation</button>
            </div>
            <section className="chat-area">
              {messages.length === 0 ? (
                <div className="chat-welcome">
                  <div className="brand-mark">◈</div>
                  <h2>Chat with your model</h2>
                  <p>Use the Model Lab for repeatable tests and saved comparisons.</p>
                </div>
              ) : (
                <div className="chat-message-list">
                  {messages.map((item) => (
                    <article className={"message " + item.role} key={item.id}>
                      <div className="avatar">{item.role === "user" ? "Y" : "◈"}</div>
                      <div className="message-body">
                        <div className="message-heading">
                          <div className="message-author">{item.role === "user" ? "You" : "Assistant"}</div>
                          <button className="copy-button" type="button" onClick={() => copyText(item.content)} disabled={!item.content}>Copy</button>
                        </div>
                        <div className="message-content">{item.content}</div>
                        <ReasoningPanel text={item.reasoning} />
                        <ToolCallsPanel toolCalls={item.tool_calls || item.metrics?.tool_calls} />
                        {item.role === "assistant" && <ResponseMetrics metrics={item.metrics} compact />}
                      </div>
                    </article>
                  ))}
                  <div ref={chatBottomRef} />
                </div>
              )}
            </section>
            {chatError && <div className="chat-error">{chatError}</div>}
            <form className="chat-composer" onSubmit={sendChatMessage}>
              <textarea
                ref={chatInputRef}
                value={chatDraft}
                onChange={(event) => setChatDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey) {
                    event.preventDefault();
                    sendChatMessage();
                  }
                }}
                rows={3}
                placeholder={loadedModels.length ? "Message your local model…" : "Load a model in Models first…"}
                disabled={chatSending || !loadedModels.length}
              />
              <div className="composer-bottom">
                <span>Enter to send · Shift + Enter for a new line</span>
                <div className="composer-actions">
                  <button className="button secondary" type="button" onClick={pasteChatText} disabled={chatSending || !loadedModels.length}>Paste</button>
                  <button className="button secondary" type="button" onClick={() => copyText(chatDraft)} disabled={!chatDraft}>Copy draft</button>
                  {chatSending
                    ? <button className="button stop-button" type="button" onClick={() => chatAbortRef.current?.abort()}>Stop</button>
                    : <button className="button primary" type="submit" disabled={!chatDraft.trim() || !loadedModels.length}>Send</button>}
                </div>
              </div>
            </form>
          </div>
        )}
      </main>
    </div>
  );
}
