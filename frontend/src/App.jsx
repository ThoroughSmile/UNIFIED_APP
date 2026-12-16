import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || "").replace(/\/+$/, "");

function apiUrl(path) {
  if (!API_BASE_URL || /^https?:\/\//i.test(path)) return path;
  return API_BASE_URL + (path.startsWith("/") ? path : "/" + path);
}

async function apiJson(url, options = {}) {
  const response = await fetch(apiUrl(url), {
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
  const [tab, setTab] = useState("chat");
  const [connection, setConnection] = useState({
    connected: false, api_mode: "unavailable", models: [], message: "Checking Workspace runtime…",
  });
  const [selectedModel, setSelectedModel] = useState("");
  const [modelBusy, setModelBusy] = useState(false);
  const [runtimeBusy, setRuntimeBusy] = useState(false);
  const [modelImportBusy, setModelImportBusy] = useState(false);
  const [modelDownloadUrl, setModelDownloadUrl] = useState("");
  const [modelDownloadBusy, setModelDownloadBusy] = useState(false);
  const [loadContext, setLoadContext] = useState("10240");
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
  const [mcpServers, setMcpServers] = useState([]);
  const [mcpConnections, setMcpConnections] = useState([]);
  const [mcpTools, setMcpTools] = useState({});
  const [mcpBusy, setMcpBusy] = useState("");
  const [mcpError, setMcpError] = useState("");
  const [mcpMessage, setMcpMessage] = useState("");
  const [mcpNewName, setMcpNewName] = useState("");
  const [mcpNewCommand, setMcpNewCommand] = useState("");
  const [mcpNewArgs, setMcpNewArgs] = useState("");
  const [mcpNewCwd, setMcpNewCwd] = useState("");
  const [mcpNewEnv, setMcpNewEnv] = useState("");
  const [mcpNewTransport, setMcpNewTransport] = useState("stdio");
  const [mcpNewUrl, setMcpNewUrl] = useState("");
  const [mcpNewHeaders, setMcpNewHeaders] = useState("");
  const [mcpNewPrivateNetwork, setMcpNewPrivateNetwork] = useState(false);
  const [mcpEdit, setMcpEdit] = useState(null);
  const [mcpDeleteConfirmId, setMcpDeleteConfirmId] = useState(null);
  const chatAbortRef = useRef(null);
  const runAbortRef = useRef(null);
  const chatBottomRef = useRef(null);
  const chatInputRef = useRef(null);
  const loadedTestIdRef = useRef("");
  const initialConversationRestoreRef = useRef(false);

  const refreshConnection = useCallback(async () => {
    try {
      const data = await apiJson("/api/status");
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
      setConnection({
        connected: false, api_mode: "unavailable", models: [], message: error.message,
      });
      return null;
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

  const refreshMcpData = useCallback(async () => {
    try {
      const [serverData, connectionData] = await Promise.all([
        apiJson("/api/mcp/servers"),
        apiJson("/api/mcp/connections"),
      ]);
      setMcpServers(serverData.servers || []);
      setMcpConnections(connectionData.connections || []);
      setMcpError("");
      return { servers: serverData.servers || [], connections: connectionData.connections || [] };
    } catch (error) {
      setMcpError("Could not load MCP configuration: " + error.message);
      return null;
    }
  }, []);

  function parseMcpKeyValueLines(rawText, label) {
    const values = {};
    for (const [index, rawLine] of rawText.split(/\r?\n/).entries()) {
      if (!rawLine.trim()) continue;
      const separator = rawLine.indexOf("=");
      if (separator < 1) {
        throw new Error(label + " line " + (index + 1) + " must use KEY=VALUE format.");
      }
      const key = rawLine.slice(0, separator).trim();
      const value = rawLine.slice(separator + 1);
      if (!key || Object.prototype.hasOwnProperty.call(values, key)) {
        throw new Error(label + " names must be non-empty and unique.");
      }
      values[key] = value;
    }
    return values;
  }

  async function createMcpServer(event) {
    event.preventDefault();
    const name = mcpNewName.trim();
    if (!name) {
      setMcpError("Enter a server name.");
      return;
    }

    let payload = { name, transport: mcpNewTransport, enabled: true };
    try {
      if (mcpNewTransport === "stdio") {
        const command = mcpNewCommand.trim();
        if (!command) {
          setMcpError("Enter a server command or executable path.");
          return;
        }
        payload = {
          ...payload,
          command,
          args: mcpNewArgs.split(/\r?\n/).filter((value) => value.length > 0),
          cwd: mcpNewCwd.trim(),
        };
        const env = parseMcpKeyValueLines(mcpNewEnv, "Environment variable");
        if (Object.keys(env).length) payload.env = env;
      } else {
        const url = mcpNewUrl.trim();
        if (!url) {
          setMcpError("Enter the remote MCP endpoint URL.");
          return;
        }
        payload.url = url;
        payload.allow_private_network = mcpNewPrivateNetwork;
        const headers = parseMcpKeyValueLines(mcpNewHeaders, "HTTP header");
        if (Object.keys(headers).length) payload.headers = headers;
      }
    } catch (error) {
      setMcpError(error.message);
      return;
    }

    setMcpBusy("create");
    setMcpError("");
    setMcpMessage("");
    try {
      const result = await apiJson("/api/mcp/servers", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setMcpNewName("");
      setMcpNewCommand("");
      setMcpNewArgs("");
      setMcpNewCwd("");
      setMcpNewEnv("");
      setMcpNewUrl("");
      setMcpNewHeaders("");
      setMcpNewPrivateNetwork(false);
      await refreshMcpData();
      setMcpMessage((result.server?.name || name) + " added. Discover tools to review permissions.");
    } catch (error) {
      setMcpError("Could not add MCP server: " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  function beginMcpServerEdit(server) {
    setMcpEdit({
      id: server.id,
      transport: server.transport,
      name: server.name,
      command: "",
      args: "",
      cwd: "",
      env: "",
      url: "",
      headers: "",
      allowPrivateNetwork: Boolean(server.allow_private_network),
      clearArguments: false,
      clearWorkingDirectory: false,
      clearCredentials: false,
    });
  }

  function updateMcpEdit(field, value) {
    setMcpEdit((current) => current ? { ...current, [field]: value } : current);
  }

  async function saveMcpServerEdit(event, server) {
    event.preventDefault();
    if (!mcpEdit || mcpEdit.id !== server.id) return;
    const name = mcpEdit.name.trim();
    if (!name) {
      setMcpError("Enter a server name.");
      return;
    }

    const payload = { name };
    try {
      if (server.transport === "stdio") {
        if (mcpEdit.command.trim()) payload.command = mcpEdit.command.trim();
        if (mcpEdit.args.trim()) {
          payload.args = mcpEdit.args.split(/\r?\n/).filter((value) => value.length > 0);
        } else if (mcpEdit.clearArguments) {
          payload.args = [];
        }
        if (mcpEdit.cwd.trim()) payload.cwd = mcpEdit.cwd.trim();
        else if (mcpEdit.clearWorkingDirectory) payload.cwd = "";
        if (mcpEdit.env.trim() || mcpEdit.clearCredentials) {
          payload.env = parseMcpKeyValueLines(mcpEdit.env, "Environment variable");
        }
      } else {
        if (mcpEdit.url.trim()) payload.url = mcpEdit.url.trim();
        payload.allow_private_network = Boolean(mcpEdit.allowPrivateNetwork);
        if (mcpEdit.headers.trim() || mcpEdit.clearCredentials) {
          payload.headers = parseMcpKeyValueLines(mcpEdit.headers, "HTTP header");
        }
      }
    } catch (error) {
      setMcpError(error.message);
      return;
    }

    setMcpBusy(server.id + ":edit");
    setMcpError("");
    setMcpMessage("");
    try {
      await apiJson("/api/mcp/servers/" + encodeURIComponent(server.id), {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      setMcpEdit(null);
      setMcpTools((current) => {
        const next = { ...current };
        delete next[server.id];
        return next;
      });
      await refreshMcpData();
      setMcpMessage(server.name + " updated. Rediscover tools and reconnect local servers.");
    } catch (error) {
      setMcpError("Could not update " + server.name + ": " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  async function inspectMcpServer(serverId) {
    setMcpBusy(serverId + ":inspect");
    setMcpError("");
    setMcpMessage("");
    try {
      const data = await apiJson("/api/mcp/servers/" + encodeURIComponent(serverId) + "/test", { method: "POST" });
      setMcpTools((current) => ({ ...current, [serverId]: data.tools || [] }));
      setMcpMessage("Discovered " + (data.visible_tools ?? data.tools?.length ?? 0) + " tool(s).");
    } catch (error) {
      setMcpError("Discovery failed: " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  async function addMcpServerFolder() {
    let selectedPath;
    try {
      selectedPath = await open({
        directory: true,
        multiple: false,
        title: "Choose an MCP server folder",
      });
    } catch (error) {
      setMcpError("Could not open the folder picker: " + error.message);
      return;
    }
    if (!selectedPath) return;

    setMcpBusy("add");
    setMcpError("");
    setMcpMessage("");
    try {
      const result = await apiJson("/api/mcp/servers/import-directory", {
        method: "POST",
        body: JSON.stringify({ path: selectedPath }),
      });
      await refreshMcpData();
      setMcpBusy("");
      if (result.server) {
        await connectMcpServer(result.server);
      }
      setMcpMessage((result.server?.name || "Server") + " added.");
    } catch (error) {
      setMcpError("Could not add this folder: " + error.message);
      setMcpBusy("");
    }
  }

  async function connectMcpServer(server) {
    if (server.transport !== "stdio" || !server.enabled) return;
    setMcpBusy(server.id + ":connect");
    setMcpError("");
    setMcpMessage("");
    try {
      await apiJson("/api/mcp/servers/" + encodeURIComponent(server.id) + "/connect", { method: "POST" });
      const data = await apiJson("/api/mcp/servers/" + encodeURIComponent(server.id) + "/test", { method: "POST" });
      setMcpTools((current) => ({ ...current, [server.id]: data.tools || [] }));
      await refreshMcpData();
      setMcpMessage(server.name + " connected. Approved tools are available to chat.");
    } catch (error) {
      setMcpError("Could not connect to " + server.name + ": " + error.message);
      await refreshMcpData();
    } finally {
      setMcpBusy("");
    }
  }

  async function disconnectMcpServer(server) {
    setMcpBusy(server.id + ":disconnect");
    setMcpError("");
    setMcpMessage("");
    try {
      await apiJson("/api/mcp/connections/" + encodeURIComponent(server.id), { method: "DELETE" });
      await refreshMcpData();
      setMcpMessage(server.name + " disconnected.");
    } catch (error) {
      setMcpError("Could not disconnect " + server.name + ": " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  async function deleteMcpServer(server) {
    setMcpBusy(server.id + ":delete");
    setMcpError("");
    setMcpMessage("");
    try {
      const result = await apiJson("/api/mcp/servers/" + encodeURIComponent(server.id), { method: "DELETE" });
      setMcpDeleteConfirmId(null);
      setMcpEdit((current) => current?.id === server.id ? null : current);
      setMcpTools((current) => {
        const next = { ...current };
        delete next[server.id];
        return next;
      });
      await refreshMcpData();
      setMcpMessage(result.credential_cleanup_pending
        ? server.name + " was removed, but one or more saved credentials could not be deleted from the operating-system credential store."
        : server.name + " removed from Workspace. The external server software was not uninstalled.");
    } catch (error) {
      setMcpError("Could not remove " + server.name + ": " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  async function setMcpServerEnabled(server, enabled) {
    setMcpBusy(server.id + ":enable");
    setMcpError("");
    setMcpMessage("");
    try {
      await apiJson("/api/mcp/servers/" + encodeURIComponent(server.id), {
        method: "PATCH",
        body: JSON.stringify({ enabled }),
      });
      await refreshMcpData();
      setMcpMessage(server.name + (enabled ? " enabled." : " disabled and disconnected."));
    } catch (error) {
      setMcpError("Could not update " + server.name + ": " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  async function setMcpToolApproval(server, tool, enabled) {
    setMcpBusy(server.id + ":" + tool.name);
    setMcpError("");
    setMcpMessage("");
    try {
      await apiJson(
        "/api/mcp/servers/" + encodeURIComponent(server.id)
          + "/tools/" + encodeURIComponent(tool.name) + "/permission",
        { method: "POST", body: JSON.stringify({ enabled }) },
      );
      await refreshMcpData();
      setMcpMessage(
        tool.name + (enabled
          ? (server.transport === "stdio"
              ? " approved. Reconnect the server to make it available to chat."
              : " approved for request-scoped remote calls.")
          : " approval revoked."),
      );
    } catch (error) {
      setMcpError("Could not update approval for " + tool.name + ": " + error.message);
    } finally {
      setMcpBusy("");
    }
  }

  useEffect(() => {
    refreshConnection();
    refreshConversations();
    refreshMcpData();
  }, [refreshConnection, refreshLabData, refreshConversations, refreshMcpData]);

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
    const maxContext = currentModel?.max_context_length;
    if (maxContext && Number(loadContext) > maxContext) {
      setLoadContext(String(maxContext));
    }
  }, [currentModel?.id, currentModel?.max_context_length]);

  useEffect(() => {
    if (activeRun) {
      setFeedbackRating(activeRun.rating || null);
      setFeedbackNotes(activeRun.notes || "");
    }
  }, [activeRunId, runs]);

  async function installRuntime() {
    if (runtimeBusy) return;
    setRuntimeBusy(true);
    setStatusMessage("Downloading and installing the llama.cpp runtime…");
    try {
      await apiJson("/api/runtime/install", { method: "POST" });
      await refreshConnection();
      setStatusMessage("llama.cpp is installed. Import a GGUF model to continue.");
    } catch (error) {
      setStatusMessage("Could not install llama.cpp: " + error.message);
    } finally {
      setRuntimeBusy(false);
    }
  }

  async function importModelFile(event) {
    const file = event.target.files?.[0];
    if (!file || modelImportBusy) return;
    setModelImportBusy(true);
    setStatusMessage("Importing " + file.name + " into Workspace…");
    try {
      const form = new FormData();
      form.append("file", file, file.name);
      const response = await fetch(apiUrl("/api/models/import"), {
        method: "POST",
        body: form,
      });
      if (!response.ok) {
        const raw = await response.text();
        let detail = raw;
        try { detail = JSON.parse(raw).detail || raw; } catch {}
        throw new Error(detail || "Model import failed.");
      }
      const result = await response.json();
      await refreshConnection();
      if (result.model?.id) setSelectedModel(result.model.id);
      setStatusMessage("Model imported into Workspace.");
    } catch (error) {
      setStatusMessage("Could not import model: " + error.message);
    } finally {
      event.target.value = "";
      setModelImportBusy(false);
    }
  }

  async function downloadModelFromLink() {
    const url = modelDownloadUrl.trim();
    if (!url || modelDownloadBusy) return;
    setModelDownloadBusy(true);
    setStatusMessage("Downloading model…");
    try {
      const result = await apiJson("/api/models/download", {
        method: "POST",
        body: JSON.stringify({ url }),
      });
      await refreshConnection();
      if (result.model?.id) setSelectedModel(result.model.id);
      setModelDownloadUrl("");
      setStatusMessage("Model added.");
    } catch (error) {
      setStatusMessage("Could not download model: " + error.message);
    } finally {
      setModelDownloadBusy(false);
    }
  }

  async function deleteSelectedModel() {
    if (!currentModel || isLoaded || modelBusy) return;
    if (!window.confirm("Remove '" + currentModel.name + "' from Workspace model storage?")) return;
    setModelBusy(true);
    setStatusMessage("");
    try {
      await apiJson("/api/models/" + encodeURIComponent(currentModel.id), { method: "DELETE" });
      setSelectedModel("");
      await refreshConnection();
      setStatusMessage("Model removed from Workspace storage.");
    } catch (error) {
      setStatusMessage("Could not remove model: " + error.message);
    } finally {
      setModelBusy(false);
    }
  }

  async function loadSelectedModel() {
    if (!currentModel || modelBusy) return;
    setModelBusy(true);
    setStatusMessage("");
    try {
      const loadResult = await apiJson("/api/models/load", {
        method: "POST",
        body: JSON.stringify({
          model: currentModel.id,
          context_length: loadContext ? Number(loadContext) : undefined,
        }),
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
      const response = await fetch(apiUrl("/api/lab/run"), {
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

      const response = await fetch(apiUrl("/api/chat/stream"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: chatModel,
          conversation_id: targetConversationId,
          messages: [...previousMessages, userMessage].map(({ role, content: text }) => ({ role, content: text })),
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

  const runtimeManagementAvailable = Boolean(connection.supports_model_management);
  const supportedReasoning = currentModel?.reasoning?.allowed_options || [];
  const runCanStart = Boolean(currentModel && currentModel.type === "llm" && isLoaded && !running && testPrompt.trim());

  return (
    <div className="workspace-shell">
      <aside className="workspace-sidebar">
        <div className="brand">
          <div className="brand-mark">◈</div>
          <div><strong>LOCAL AI</strong><span>WORKSPACE</span></div>
        </div>
        <div className="primary-nav">
          <button className={tab === "chat" ? "active" : ""} type="button" onClick={() => setTab("chat")}>
            <span>▤</span> Chat
          </button>
          <button className={tab === "mcp" ? "active" : ""} type="button" onClick={() => { setTab("mcp"); refreshMcpData(); }}>
            <span>⌘</span> MCP
          </button>
          <button className={tab === "settings" ? "active" : ""} type="button" onClick={() => { setTab("settings"); refreshConnection(); }}>
            <span>⚙</span> Settings
          </button>
        </div>

        <div className="sidebar-section-head">
          <span>{tab === "chat" ? "CONVERSATIONS" : tab === "mcp" ? "MCP SERVERS" : "SETTINGS"}</span>
          {tab === "chat" && <button type="button" onClick={newConversation} title="New conversation">＋</button>}
          {tab === "mcp" && <button type="button" onClick={refreshMcpData} title="Refresh servers">↻</button>}
        </div>

        {tab === "chat" ? (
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
        ) : tab === "mcp" ? (
          <div className="sidebar-model-list">
            {mcpServers.map((server) => (
              <button className="sidebar-model" key={server.id} type="button" onClick={() => setTab("mcp")} title={server.name}>
                <span className="model-dot" />
                <span className="sidebar-model-text"><strong>{server.name}</strong></span>
              </button>
            ))}
            {!mcpServers.length && <p className="sidebar-empty">No servers added.</p>}
          </div>
        ) : null}

      </aside>

      <main className="workspace-main">
        <header className="workspace-topbar">
          <div>
            <div className="topbar-kicker">LOCAL AI WORKSPACE</div>
            <h1>{tab === "settings" ? "Settings" : tab === "chat" ? "Chat" : "MCP"}</h1>
          </div>
          <div className="topbar-right">
            <button className="icon-button" type="button" onClick={() => { refreshConnection(); refreshConversations(conversationSearch); refreshMcpData(); }} title="Refresh">↻</button>
          </div>
        </header>

        {tab === "settings" ? (
          <div className="settings-page">
            <section className="panel settings-section">
              <div className="section-heading">
                <div>
                  <h2>AI engine</h2>
                  <p>{connection.runtime?.installed
                    ? (connection.runtime?.runtime_source === "existing"
                      ? "An existing installation was found and can be used."
                      : "The engine is ready.")
                    : "No compatible installation was found. Workspace can set one up for you."}</p>
                </div>
                <span className={"engine-state" + (connection.runtime?.installed ? " ready" : "")}>
                  {connection.runtime?.installed ? "Ready" : "Not set up"}
                </span>
              </div>
              <div className="settings-actions">
                {!connection.runtime?.installed && (
                  <button className="button primary" type="button" onClick={installRuntime} disabled={runtimeBusy}>
                    {runtimeBusy ? "Setting up…" : "Set up engine"}
                  </button>
                )}
                <button className="button secondary" type="button" onClick={refreshConnection} disabled={runtimeBusy || modelBusy}>
                  Check again
                </button>
              </div>
              {runtimeBusy && <p className="inline-hint">Setting up the engine. Keep Workspace open.</p>}
            </section>

            <section className="panel settings-section">
              <div className="section-heading">
                <div>
                  <h2>Models</h2>
                  <p>Add a model to Workspace. You can load it after it has been added.</p>
                </div>
                <span className="model-count">{connection.models.length} saved</span>
              </div>

              <div className="model-add-actions">
                <label className="button secondary" htmlFor="workspace-model-file">
                  {modelImportBusy ? "Adding…" : "Import from computer"}
                </label>
                <input
                  id="workspace-model-file"
                  type="file"
                  accept=".gguf,application/octet-stream"
                  onChange={importModelFile}
                  disabled={modelImportBusy}
                  hidden
                />
              </div>

              <form className="model-download-form" onSubmit={(event) => { event.preventDefault(); downloadModelFromLink(); }}>
                <label htmlFor="model-download-url">Or paste a Hugging Face model link</label>
                <div className="model-download-row">
                  <input
                    id="model-download-url"
                    type="url"
                    value={modelDownloadUrl}
                    onChange={(event) => setModelDownloadUrl(event.target.value)}
                    placeholder="https://huggingface.co/…/model.gguf"
                    maxLength={4096}
                    disabled={modelDownloadBusy}
                  />
                  <button className="button primary" type="submit" disabled={!modelDownloadUrl.trim() || modelDownloadBusy}>
                    {modelDownloadBusy ? "Downloading…" : "Download"}
                  </button>
                </div>
              </form>

              {connection.models.length ? (
                <div className="settings-model-list">
                  {connection.models.map((model) => (
                    <button
                      type="button"
                      key={model.id}
                      className={"settings-model-item" + (selectedModel === model.id ? " selected" : "")}
                      onClick={() => setSelectedModel(model.id)}
                    >
                      <span className="settings-model-name">{model.name}</span>
                      <span className="settings-model-size">{formatBytes(model.size_bytes)}</span>
                      <span className={"model-state" + (model.is_loaded ? " loaded" : "")}>
                        {model.is_loaded ? "Loaded" : "Not loaded"}
                      </span>
                    </button>
                  ))}
                </div>
              ) : (
                <div className="empty-state settings-empty">No models added yet.</div>
              )}

              {currentModel && (
                <div className="settings-selected-model">
                  <div>
                    <strong>{currentModel.name}</strong>
                    <ModelMeta model={currentModel} />
                  </div>
                  <div className="settings-model-controls">
                    <label className="load-context">
                      Context length
                      <input
                        type="number"
                        min="256"
                        max={currentModel.max_context_length || 1048576}
                        value={loadContext}
                        onChange={(event) => setLoadContext(event.target.value)}
                        disabled={isLoaded || modelBusy}
                      />
                    </label>
                    {isLoaded ? (
                      <button className="button secondary" type="button" onClick={unloadSelectedModel} disabled={modelBusy}>
                        {modelBusy ? "Working…" : "Unload"}
                      </button>
                    ) : (
                      <button
                        className="button primary"
                        type="button"
                        onClick={loadSelectedModel}
                        disabled={!connection.runtime?.installed || modelBusy}
                      >
                        {modelBusy ? "Loading…" : "Load"}
                      </button>
                    )}
                    <button className="button secondary" type="button" onClick={deleteSelectedModel} disabled={isLoaded || modelBusy}>
                      Remove
                    </button>
                  </div>
                </div>
              )}
              {statusMessage && <p className="status-message">{statusMessage}</p>}
              {!connection.runtime?.installed && connection.models.length > 0 && (
                <p className="inline-hint">Set up the engine above to load a model.</p>
              )}
            </section>
          </div>
        ) : tab === "chat" ? (        ) : tab === "chat" ? (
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
                <span className="chat-integrations-note">Workspace-managed MCP tools are available when approved.</span>
              </div>
              <button className="button secondary" type="button" onClick={newConversation} disabled={chatSending}>New conversation</button>
            </div>
            <section className="chat-area">
              {messages.length === 0 ? (
                <div className="chat-welcome">
                  <div className="brand-mark">◈</div>
                  <h2>Chat with your model</h2>
                  <p>Your conversations stay on this computer.</p>
                </div>
              ) : (
          <div className="mcp-page">
            <section className="panel mcp-overview">
              <div className="section-heading">
                <div>
                  <h2>MCP servers</h2>
                  <p>Select the folder that contains a local server.</p>
                </div>
                <button className="button primary" type="button" onClick={addMcpServerFolder} disabled={Boolean(mcpBusy)}>
                  {mcpBusy === "add" ? "Adding…" : "Add server"}
                </button>
              </div>
              {mcpError && <p className="status-message error">{mcpError}</p>}
              {mcpMessage && <p className="mcp-status-message">{mcpMessage}</p>}
              {!mcpServers.length ? (
                <div className="empty-state mcp-empty">No servers added yet.</div>
              ) : (
                <div className="mcp-server-list">
                  {mcpServers.map((server) => {
                    const connectionState = mcpConnections.find((item) => item.server_id === server.id);
                    const connected = connectionState?.connected === true;
                    const tools = mcpTools[server.id] || [];
                    const busy = mcpBusy.startsWith(server.id + ":");
                    return (
                      <article className="mcp-server-card" key={server.id}>
                        <div className="mcp-server-heading">
                          <div>
                            <h3>{server.name}</h3>
                            <div className="mcp-server-meta">
                              {connected ? "Connected" : server.enabled ? "Not connected" : "Disabled"}
                            </div>
                          </div>
                          <span className={"mcp-state-pill" + (connected ? " connected" : "")}>
                            {connected ? "Ready" : server.enabled ? "Stopped" : "Disabled"}
                          </span>
                        </div>
                        <div className="mcp-server-actions">
                          {connected ? (
                            <button className="button secondary" type="button" onClick={() => disconnectMcpServer(server)} disabled={busy || Boolean(mcpBusy)}>
                              {mcpBusy === server.id + ":disconnect" ? "Stopping…" : "Stop"}
                            </button>
                          ) : (
                            <button className="button primary" type="button" onClick={() => connectMcpServer(server)} disabled={!server.enabled || busy || Boolean(mcpBusy)}>
                              {mcpBusy === server.id + ":connect" ? "Starting…" : "Start"}
                            </button>
                          )}
                          <button className="button secondary" type="button" onClick={() => {
                            if (window.confirm("Remove " + server.name + "?")) deleteMcpServer(server);
                          }} disabled={Boolean(mcpBusy)}>
                            Remove
                          </button>
                        </div>
                        {tools.length > 0 && (
                          <div className="mcp-tools">
                            <div className="mcp-tools-heading">Available tools</div>
                            {tools.map((tool) => {
                              const approved = (server.allowed_tools || []).includes(tool.name);
                              return (
                                <div className="mcp-tool-row" key={tool.name}>
                                  <div className="mcp-tool-main">
                                    <strong>{tool.name}</strong>
                                    {tool.description && <p>{tool.description}</p>}
                                  </div>
                                  <label className="mcp-approval">
                                    <input
                                      type="checkbox"
                                      checked={approved}
                                      disabled={!server.enabled || Boolean(mcpBusy)}
                                      onChange={(event) => setMcpToolApproval(server, tool, event.target.checked)}
                                    />
                                    <span>{approved ? "Allow" : "Off"}</span>
                                  </label>
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </article>
                    );
                  })}
                </div>
              )}
            </section>
          </div>
        )}

      </main>
    </div>
  );
}
