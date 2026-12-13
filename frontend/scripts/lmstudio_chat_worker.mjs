import { Chat, LMStudioClient } from "@lmstudio/sdk";
import { resolveLmStudioApiToken } from "./lmstudio_auth.mjs";
import { openAvailablePluginSessions } from "./lmstudio_plugins.mjs";

function emit(type, payload = {}) {
  process.stdout.write(JSON.stringify({ type, ...payload }) + "\n");
}

async function readInput() {
  let raw = "";
  for await (const chunk of process.stdin) raw += chunk;
  return JSON.parse(raw);
}

function toWebSocketUrl(baseUrl) {
  const url = new URL(baseUrl);
  if (url.protocol === "http:") url.protocol = "ws:";
  else if (url.protocol === "https:") url.protocol = "wss:";
  if (!["ws:", "wss:"].includes(url.protocol)) {
    throw new Error("LM Studio base URL must use HTTP or HTTPS.");
  }
  url.pathname = url.pathname.replace(/\/$/, "");
  return url.toString().replace(/\/$/, "");
}

function finiteNumber(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function permissionHelp(message, apiTokenPresent) {
  if (/permission denied to use plugin/i.test(message)) {
    return message +
      "\n\nWorkspace could not open the configured MCP plugin. In LM Studio, open Developer → Server Settings, enable Require Authentication and Allow calling servers from mcp.json, and use an API token with plugin-use permission. If those settings are already enabled, check that the server-level plugin-use permission is not denied. Save the LM Studio token in Workspace's Model server panel and retry.";
  }
  if (!apiTokenPresent && /(authentication|required.*token|unauthorized)/i.test(message)) {
    return message +
      "\n\nThis LM Studio server requires an API token. Create one in Developer → Server Settings → Manage Tokens, then save it in Workspace's Model server panel.";
  }
  return message;
}

async function main() {
  const input = await readInput();
  const settings = input.settings || {};
  const integrations = Array.isArray(input.integrations) ? input.integrations : [];
  const apiToken = resolveLmStudioApiToken(input.api_token, process.env.LM_API_TOKEN);
  const client = new LMStudioClient({
    baseUrl: toWebSocketUrl(input.base_url),
    ...(apiToken ? { apiToken } : {}),
  });
  const pluginSessions = [];
  const toolCalls = new Map();
  const usage = {
    input_tokens: 0,
    total_output_tokens: 0,
    tokens_per_second: null,
    time_to_first_token_seconds: null,
    reasoning_output_tokens: 0,
    prompt_processing_ms: null,
  };
  let weightedGenerationSeconds = 0;
  let generationStatsSeen = false;
  let promptProcessingStart = null;
  let promptProcessingEnd = null;

  function recordPromptProgress(progress) {
    const now = performance.now();
    if (progress <= 0 && promptProcessingStart === null) promptProcessingStart = now;
    if (progress >= 1) {
      promptProcessingEnd = now;
      if (promptProcessingStart !== null) {
        usage.prompt_processing_ms = (usage.prompt_processing_ms || 0) +
          Math.max(0, promptProcessingEnd - promptProcessingStart);
      }
      promptProcessingStart = null;
    }
  }

  function recordPredictionResult(result) {
    const stats = result?.stats || {};
    const promptTokens = finiteNumber(stats.promptTokensCount);
    const outputTokens = finiteNumber(stats.predictedTokensCount);
    const tokensPerSecond = finiteNumber(stats.tokensPerSecond);
    const ttft = finiteNumber(stats.timeToFirstTokenSec);
    if (promptTokens !== null) usage.input_tokens += promptTokens;
    if (outputTokens !== null) usage.total_output_tokens += outputTokens;
    if (tokensPerSecond !== null && tokensPerSecond > 0 && outputTokens !== null) {
      weightedGenerationSeconds += outputTokens / tokensPerSecond;
      generationStatsSeen = true;
    }
    if (usage.time_to_first_token_seconds === null && ttft !== null) {
      usage.time_to_first_token_seconds = ttft;
    }
  }

  const predictionOptions = {
    temperature: settings.temperature,
    topPSampling: settings.top_p,
    repeatPenalty: settings.repeat_penalty,
    maxTokens: settings.max_output_tokens,
    ...(settings.top_k == null ? {} : { topKSampling: settings.top_k }),
    ...(settings.min_p == null ? {} : { minPSampling: settings.min_p }),
    ...(settings.reasoning_budget_tokens == null
      ? {}
      : { reasoningBudget: settings.reasoning_budget_tokens }),
    onPredictionFragment(fragment) {
      const content = typeof fragment.content === "string" ? fragment.content : "";
      if (!content || fragment.reasoningType === "reasoningStartTag" ||
          fragment.reasoningType === "reasoningEndTag") return;
      const tokens = finiteNumber(fragment.tokensCount) || 0;
      if (fragment.reasoningType === "reasoning") {
        usage.reasoning_output_tokens += tokens;
        emit("reasoning", { content });
      } else {
        emit("delta", { content });
      }
    },
    onPromptProcessingProgress(progress) {
      recordPromptProgress(progress);
    },
  };

  function callKey(roundIndex, callId) {
    return String(roundIndex) + ":" + String(callId);
  }

  const actionCallbacks = {
    ...predictionOptions,
    onFirstToken() {},
    onPredictionCompleted(result) {
      recordPredictionResult(result);
    },
    onPromptProcessingProgress(_roundIndex, progress) {
      recordPromptProgress(progress);
    },
    onToolCallRequestStart(roundIndex, callId, info) {
      const key = callKey(roundIndex, callId);
      const call = {
        call_id: key,
        tool: "Preparing tool call",
        provider_info: {},
        status: "running",
      };
      if (info?.toolCallId) call.runtime_call_id = info.toolCallId;
      toolCalls.set(key, call);
      emit("tool_call", { call });
    },
    onToolCallRequestNameReceived(roundIndex, callId, name) {
      const call = toolCalls.get(callKey(roundIndex, callId));
      if (!call) return;
      call.tool = name;
      const provider = toolProviderByName.get(name);
      if (provider) call.provider_info = { plugin_id: provider };
      emit("tool_call", { call });
    },
    onToolCallRequestEnd(roundIndex, callId, info) {
      const call = toolCalls.get(callKey(roundIndex, callId)) || {
        call_id: callKey(roundIndex, callId),
        status: "running",
      };
      const request = info?.toolCallRequest || {};
      call.tool = request.name || call.tool || "Unknown tool";
      call.arguments = request.arguments ?? {};
      const provider = toolProviderByName.get(call.tool);
      if (provider) call.provider_info = { plugin_id: provider };
      call.status = "running";
      toolCalls.set(callKey(roundIndex, callId), call);
      emit("tool_call", { call });
    },
    onToolCallSuccess(roundIndex, callId, result) {
      const call = toolCalls.get(callKey(roundIndex, callId));
      if (!call) return;
      call.output = String(result?.content ?? "").slice(0, 12000);
      call.status = "complete";
      emit("tool_call", { call });
    },
    onToolCallResult(roundIndex, callId, result) {
      const call = toolCalls.get(callKey(roundIndex, callId));
      if (!call || call.status === "complete") return;
      call.output = String(result?.content ?? "").slice(0, 12000);
      call.status = "complete";
      emit("tool_call", { call });
    },
    onToolCallRequestFailure(roundIndex, callId, error) {
      const call = toolCalls.get(callKey(roundIndex, callId)) || {
        call_id: callKey(roundIndex, callId),
        status: "failed",
      };
      call.reason = error?.message || String(error);
      call.status = "failed";
      emit("tool_call", { call });
    },
  };

  const toolProviderByName = new Map();
  try {
    const model = await client.llm.model(input.model, { verbose: false });

    const pluginResult = await openAvailablePluginSessions(client, integrations);
    for (const { pluginId, session } of pluginResult.available) {
      pluginSessions.push(session);
      for (const remoteTool of session.tools || []) {
        toolProviderByName.set(remoteTool.name, pluginId);
      }
    }
    for (const { pluginId, error } of pluginResult.unavailable) {
      const permissionDenied = /permission denied to use plugin/i.test(
        error instanceof Error ? error.message : String(error),
      );
      emit("warning", {
        integration_id: pluginId,
        message: permissionDenied
          ? `LM Studio denied MCP integration "${pluginId}". The model response is continuing without that integration. Check the plugin-use permission in LM Studio Server Settings.`
          : `Workspace could not open MCP integration "${pluginId}". The model response is continuing without that integration.`,
      });
    }
    const tools = pluginSessions.flatMap(session => session.tools || []);
    emit("ready", {
      integration_count: pluginResult.available.length,
      configured_integration_count: integrations.length,
      tool_count: tools.length,
    });

    const messages = [];
    if (typeof settings.system_prompt === "string" && settings.system_prompt.trim()) {
      messages.push({ role: "system", content: settings.system_prompt });
    }
    for (const message of (input.messages || [])) {
      if (["system", "user", "assistant"].includes(message.role) &&
          typeof message.content === "string") {
        messages.push({ role: message.role, content: message.content });
      }
    }

    const chat = Chat.from(messages);

    if (tools.length > 0) {
      await model.act(chat, tools, {
        ...actionCallbacks,
        maxPredictionRounds: 8,
        allowParallelToolExecution: false,
      });
    } else {
      const responseOptions = {
        ...predictionOptions,
        onPromptProcessingProgress(progress) {
          recordPromptProgress(progress);
        },
      };
      const prediction = model.respond(chat, responseOptions);
      const result = await prediction;
      recordPredictionResult(result);
    }

    usage.tokens_per_second = generationStatsSeen && weightedGenerationSeconds > 0
      ? usage.total_output_tokens / weightedGenerationSeconds
      : null;
    emit("summary", {
      usage,
      tool_calls: Array.from(toolCalls.values()),
      integration_count: pluginResult.available.length,
      configured_integration_count: integrations.length,
      tool_count: tools.length,
    });
  } catch (error) {
    const message = permissionHelp(
      error instanceof Error ? error.message : String(error),
      Boolean(input.api_token),
    );
    emit("error", { message });
    process.exitCode = 1;
  } finally {
    for (const session of pluginSessions) {
      try {
        session[Symbol.dispose]();
      } catch { /* The server may already have closed the session. */ }
    }
    try {
      await client[Symbol.asyncDispose]();
    } catch { /* Preserve the original request result. */ }
  }
}

main().catch(error => {
  emit("error", { message: error instanceof Error ? error.message : String(error) });
  process.exitCode = 1;
});
