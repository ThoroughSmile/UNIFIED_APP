import { consumeSse } from "./sse.js";

const defaultNow = () => (
  typeof performance !== "undefined" && typeof performance.now === "function"
    ? performance.now()
    : Date.now()
);

export class ChatStreamError extends Error {
  constructor(message, state = {}) {
    super(message);
    this.name = "ChatStreamError";
    this.aborted = Boolean(state.aborted);
    this.timedOut = Boolean(state.timedOut);
    this.partial = state.partial || null;
  }
}

function finalMessageFromEvent(event) {
  if (typeof event.message === "string") return event.message;
  if (typeof event.output?.text === "string") return event.output.text;
  if (typeof event.choices?.[0]?.message?.content === "string") return event.choices[0].message.content;
  return "";
}

/**
 * Own fetch, SSE framing, model/tool progress, approvals, and the no-visible-answer
 * deadline. React owns rendering and persistence, not transport state machines.
 */
export async function executeChatStream({
  url,
  payload,
  signal,
  fetchImpl = fetch,
  noVisibleAnswerTimeoutMs = 90_000,
  pollIntervalMs = 250,
  onActivity = () => {},
  onAnswer = () => {},
  onReasoning = () => {},
  onToolCalls = () => {},
  onMetrics = () => {},
  onDone = () => {},
  onToolApproval,
  now = defaultNow,
}) {
  if (!Number.isFinite(noVisibleAnswerTimeoutMs) || noVisibleAnswerTimeoutMs <= 0) {
    throw new TypeError("noVisibleAnswerTimeoutMs must be a positive number.");
  }
  const startedAt = now();
  const controller = new AbortController();
  let externalAbort = false;
  let timedOut = false;
  let approvalPending = false;
  let answer = "";
  let reasoning = "";
  let metrics = null;
  let toolCalls = [];
  let streamCompleted = false;
  let streamError = "";
  let firstGeneratedAt = null;
  let firstVisibleAt = null;
  let noVisibleElapsed = 0;
  let lastWatchAt = startedAt;

  const abortFromCaller = () => {
    externalAbort = true;
    controller.abort(signal?.reason);
  };
  if (signal?.aborted) abortFromCaller();
  else signal?.addEventListener("abort", abortFromCaller, { once: true });

  const watchdog = setInterval(() => {
    if (streamCompleted || answer) return;
    const tick = now();
    const toolActive = approvalPending || toolCalls.some((call) => call && call.status === "running");
    const elapsed = Math.max(0, tick - lastWatchAt);
    lastWatchAt = tick;
    if (!toolActive) noVisibleElapsed += elapsed;
    if (!toolActive && noVisibleElapsed >= noVisibleAnswerTimeoutMs) {
      timedOut = true;
      controller.abort();
    }
  }, pollIntervalMs);

  const partial = () => ({
    answer,
    reasoning,
    metrics,
    toolCalls,
    streamCompleted,
    firstGeneratedMs: firstGeneratedAt === null ? null : Math.round(firstGeneratedAt - startedAt),
    firstVisibleMs: firstVisibleAt === null ? null : Math.round(firstVisibleAt - startedAt),
  });

  try {
    if (controller.signal.aborted) {
      throw new ChatStreamError("The chat request was stopped.", { aborted: true, partial: partial() });
    }
    const response = await fetchImpl(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    if (!response.ok) {
      const body = await response.text().catch(() => "");
      throw new ChatStreamError(body || ("Chat request failed with HTTP " + response.status + "."));
    }

    await consumeSse(response, async (event) => {
      const tick = now();
      if (event.type === "heartbeat") {
        const elapsedSeconds = Math.max(1, Math.floor((tick - startedAt) / 1000));
        const stage = answer
          ? "Generating visible answer"
          : reasoning
            ? "Model is reasoning; no visible answer yet"
            : "Model is processing; no visible answer yet";
        onActivity(stage + " (" + elapsedSeconds + "s elapsed).");
      } else if (event.type === "progress") {
        const stage = String(event.stage || "model");
        const messages = {
          prompt_processing: "Processing the prompt…",
          model_load: "Loading model…",
          generating: "Generating answer…",
        };
        onActivity(messages[stage] || ("Model stage: " + stage + "…"));
      } else if (event.type === "delta" || event.type === "text_delta") {
        const fragment = typeof event.content === "string" ? event.content : "";
        if (fragment) {
          if (firstGeneratedAt === null) firstGeneratedAt = tick;
          if (firstVisibleAt === null) firstVisibleAt = tick;
          answer += fragment;
          onActivity("Generating visible answer…");
          onAnswer(answer, { replace: false, fragment });
        }
      } else if (event.type === "replace") {
        answer = typeof event.content === "string" ? event.content : "";
        if (answer) {
          if (firstGeneratedAt === null) firstGeneratedAt = tick;
          if (firstVisibleAt === null) firstVisibleAt = tick;
          onActivity("Generating visible answer…");
        }
        onAnswer(answer, { replace: true, fragment: answer });
      } else if (event.type === "finished") {
        const finalAnswer = finalMessageFromEvent(event);
        if (finalAnswer && finalAnswer !== answer) {
          answer = finalAnswer;
          if (firstGeneratedAt === null) firstGeneratedAt = tick;
          if (firstVisibleAt === null) firstVisibleAt = tick;
          onActivity("Finishing answer…");
          onAnswer(answer, { replace: true, fragment: answer });
        }
      } else if (event.type === "reasoning") {
        const fragment = typeof event.content === "string" ? event.content : "";
        if (fragment) {
          if (firstGeneratedAt === null) firstGeneratedAt = tick;
          reasoning += fragment;
          if (!answer) onActivity("Model is reasoning; no visible answer yet…");
          onReasoning(reasoning, fragment);
        }
      } else if (event.type === "tool_call") {
        const call = event.call;
        if (call && typeof call === "object") {
          const existing = toolCalls.findIndex((item) => item.call_id === call.call_id);
          toolCalls = existing >= 0
            ? toolCalls.map((item, index) => index === existing ? call : item)
            : [...toolCalls, call];
          onToolCalls(toolCalls);
        }
      } else if (event.type === "tool_approval_required") {
        if (typeof onToolApproval !== "function") {
          throw new Error("The model requested a tool approval, but Workspace has no approval handler.");
        }
        approvalPending = true;
        try {
          await onToolApproval(event);
        } finally {
          approvalPending = false;
        }
      } else if (event.type === "metrics") {
        metrics = { ...(event.metrics || {}), tool_calls: toolCalls };
        onMetrics(metrics);
      } else if (event.type === "error") {
        streamError = String(event.message || "The model reported an inference error.");
      } else if (event.type === "done") {
        streamCompleted = true;
        if (event.error && !streamError) streamError = String(event.error);
        onDone({ error: streamError });
      }
    }, { signal: controller.signal });

    if (timedOut) {
      throw new ChatStreamError(
        "The model produced no visible answer within " + Math.round(noVisibleAnswerTimeoutMs / 1000) + " seconds.",
        { aborted: true, timedOut: true, partial: partial() },
      );
    }
    if (controller.signal.aborted || externalAbort) {
      throw new ChatStreamError("The chat request was stopped.", { aborted: true, partial: partial() });
    }
    if (!streamCompleted) {
      throw new ChatStreamError("The chat stream closed before Workspace received its completion event.", {
        partial: partial(),
      });
    }
    if (streamError) throw new ChatStreamError(streamError, { partial: partial() });
    if (!answer.trim()) {
      throw new ChatStreamError(
        "The model completed the request without producing visible answer text.",
        { partial: partial() },
      );
    }
    return { ...partial(), elapsedMs: Math.round(now() - startedAt) };
  } catch (error) {
    if (error instanceof ChatStreamError) throw error;
    const aborted = controller.signal.aborted || externalAbort || error?.name === "AbortError";
    if (timedOut) {
      throw new ChatStreamError(
        "The model produced no visible answer within " + Math.round(noVisibleAnswerTimeoutMs / 1000) + " seconds. Workspace stopped the stalled request.",
        { aborted: true, timedOut: true, partial: partial() },
      );
    }
    throw new ChatStreamError(
      aborted ? "The chat request was stopped." : (error?.message || "The chat stream failed."),
      { aborted, partial: partial() },
    );
  } finally {
    clearInterval(watchdog);
    signal?.removeEventListener("abort", abortFromCaller);
  }
}
