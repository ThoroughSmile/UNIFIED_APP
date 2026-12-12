import { useCallback, useEffect, useRef, useState } from "react";

function makeId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2);
}

async function apiJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const detail = await response.text();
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

function ResponseMetrics({ metrics }) {
  if (!metrics) return null;

  const entries = [
    ["Prompt tokens", metrics.prompt_tokens],
    ["Output tokens", metrics.completion_tokens],
    ["Prompt processing", formatDuration(metrics.prompt_processing_ms)],
    ["Prompt speed", formatRate(metrics.prompt_tokens_per_second)],
    ["Time to first token", formatDuration(metrics.time_to_first_token_ms)],
    ["Generation", formatDuration(metrics.generation_duration_ms)],
    ["Generation speed", formatRate(metrics.output_tokens_per_second)],
    ["Total time", formatDuration(metrics.total_duration_ms)],
  ];

  return (
    <div className="response-metrics">
      <div className="metrics-heading">PERFORMANCE</div>
      <div className="metrics-grid">
        {entries.map(([label, value]) => (
          <div className="metric" key={label}>
            <span>{label}</span>
            <strong>{value == null ? "Not reported" : value}</strong>
          </div>
        ))}
      </div>
      {metrics.reasoning_tokens != null && metrics.reasoning_tokens > 0 && (
        <div className="metrics-note">
          {metrics.reasoning_tokens} reasoning tokens reported by the model server.
        </div>
      )}
      {metrics.usage_available === false && (
        <div className="metrics-note">
          This server did not report token usage. Timing and character counts are still available where measurable.
        </div>
      )}
      {metrics.aborted && <div className="metrics-note">Response stopped before completion.</div>}
    </div>
  );
}

export default function App() {
  const [connection, setConnection] = useState({ state: "checking", models: [], message: "" });
  const [model, setModel] = useState("");
  const [messages, setMessages] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [activeConversationId, setActiveConversationId] = useState(null);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [checking, setChecking] = useState(false);
  const [clipboardMessage, setClipboardMessage] = useState("");
  const abortRef = useRef(null);
  const bottomRef = useRef(null);
  const inputRef = useRef(null);

  const refreshConnection = useCallback(async () => {
    setChecking(true);
    try {
      const data = await apiJson("/api/status");
      const models = Array.isArray(data.models) ? data.models : [];
      setConnection({
        state: data.connected ? "connected" : "offline",
        models,
        message: data.message || "",
      });
      setModel((current) => current && models.some((item) => item.id === current)
        ? current : (models[0]?.id || ""));
    } catch (error) {
      setConnection({ state: "unavailable", models: [], message: error.message });
    } finally {
      setChecking(false);
    }
  }, []);

  const refreshConversations = useCallback(async () => {
    try {
      const data = await apiJson("/api/conversations");
      setConversations(data.conversations || []);
      return data.conversations || [];
    } catch (error) {
      setClipboardMessage("Could not load conversation history: " + error.message);
      return [];
    }
  }, []);

  const openConversation = useCallback(async (conversationId) => {
    if (sending) return;
    try {
      const data = await apiJson("/api/conversations/" + encodeURIComponent(conversationId));
      setActiveConversationId(data.conversation.id);
      setMessages((data.messages || []).map((message) => ({
        id: message.id,
        role: message.role,
        content: message.content,
        metrics: message.metrics,
      })));
      setDraft("");
    } catch (error) {
      setClipboardMessage("Could not open conversation: " + error.message);
    }
  }, [sending]);

  useEffect(() => { refreshConnection(); }, [refreshConnection]);

  useEffect(() => {
    let cancelled = false;
    async function restoreHistory() {
      const items = await refreshConversations();
      if (!cancelled && items.length > 0) {
        const data = await apiJson("/api/conversations/" + encodeURIComponent(items[0].id));
        if (!cancelled) {
          setActiveConversationId(data.conversation.id);
          setMessages((data.messages || []).map((message) => ({
            id: message.id,
            role: message.role,
            content: message.content,
            metrics: message.metrics,
          })));
        }
      }
    }
    restoreHistory().catch((error) => {
      if (!cancelled) setClipboardMessage("Could not restore conversation: " + error.message);
    });
    return () => { cancelled = true; };
  }, [refreshConversations]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      setClipboardMessage("Copied to clipboard.");
    } catch {
      setClipboardMessage("Clipboard access was blocked by the browser.");
    }
  }

  async function pasteText() {
    try {
      const text = await navigator.clipboard.readText();
      if (text) {
        setDraft((current) => current + text);
        inputRef.current?.focus();
        setClipboardMessage("Pasted from clipboard.");
      }
    } catch {
      setClipboardMessage("Clipboard paste was blocked. You can still use Ctrl+V in the message box.");
    }
  }

  function updateAssistant(id, changes) {
    setMessages((current) => current.map((item) =>
      item.id === id ? { ...item, ...changes } : item
    ));
  }

  async function sendMessage(event) {
    event?.preventDefault();
    const content = draft.trim();
    if (!content || !model || sending || connection.state !== "connected") return;

    const userMessage = { id: makeId(), role: "user", content };
    const assistantMessage = { id: makeId(), role: "assistant", content: "", metrics: null };
    setMessages((current) => [...current, userMessage, assistantMessage]);
    setDraft("");
    setSending(true);
    setClipboardMessage("");

    const controller = new AbortController();
    abortRef.current = controller;
    const startedAt = performance.now();
    let assistantContent = "";
    let responseMetrics = null;
    let targetConversationId = activeConversationId;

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
      await refreshConversations();

      const response = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model,
          messages: [...messages, userMessage].map(({ role, content: text }) => ({ role, content: text })),
        }),
        signal: controller.signal,
      });
      if (!response.ok) throw new Error("Workspace API returned HTTP " + response.status);
      if (!response.body) throw new Error("The server did not return a response stream.");

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      function processBlock(block) {
        const line = block.split(/\r?\n/).find((item) => item.startsWith("data:"));
        if (!line) return;
        const raw = line.slice(5).trim();
        if (!raw) return;
        const message = JSON.parse(raw);
        if (message.type === "delta" && message.content) {
          assistantContent += message.content;
          updateAssistant(assistantMessage.id, { content: assistantContent });
        } else if (message.type === "metrics") {
          responseMetrics = message.metrics || null;
          updateAssistant(assistantMessage.id, { metrics: responseMetrics });
        } else if (message.type === "error") {
          throw new Error(message.message || "The model server reported an error.");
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
    } catch (error) {
      if (error.name !== "AbortError") {
        assistantContent = assistantContent
          ? assistantContent + "\n\n[Connection error: " + error.message + "]"
          : "I couldn't complete that request. " + error.message;
        updateAssistant(assistantMessage.id, { content: assistantContent });
      } else {
        responseMetrics = {
          aborted: true,
          total_duration_ms: performance.now() - startedAt,
          usage_available: false,
        };
        updateAssistant(assistantMessage.id, { metrics: responseMetrics });
      }
    } finally {
      if (targetConversationId && assistantContent) {
        try {
          await apiJson("/api/conversations/" + encodeURIComponent(targetConversationId) + "/messages", {
            method: "POST",
            body: JSON.stringify({
              role: "assistant",
              content: assistantContent,
              metrics: responseMetrics,
            }),
          });
          await refreshConversations();
        } catch (error) {
          setClipboardMessage("Response displayed but could not be saved: " + error.message);
        }
      }
      abortRef.current = null;
      setSending(false);
      inputRef.current?.focus();
    }
  }

  function newConversation() {
    if (sending) return;
    setActiveConversationId(null);
    setMessages([]);
    setDraft("");
    inputRef.current?.focus();
  }

  const connected = connection.state === "connected";
  const modelCount = connection.models.length;

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-mark">◈</div>
          <div><strong>WORKSPACE</strong><span>LOCAL AI</span></div>
        </div>

        <button className="new-chat" onClick={newConversation} type="button" disabled={sending}>
          <span>＋</span> New conversation
        </button>

        <div className="section-label">CONVERSATIONS</div>
        {conversations.length > 0 ? (
          <div className="conversation-history">
            {conversations.map((item) => (
              <button
                className={"conversation-item" + (item.id === activeConversationId ? " active" : "")}
                key={item.id}
                onClick={() => openConversation(item.id)}
                type="button"
                disabled={sending}
                title={item.title}
              >
                <span className="conversation-icon">▤</span>
                <span>{item.title}</span>
              </button>
            ))}
          </div>
        ) : (
          <p className="empty-sidebar">Your conversations will appear here.</p>
        )}

        <div className="sidebar-bottom">
          <div className={"runtime " + (connected ? "online" : "")}>
            <span className="status-light" />
            <div><strong>Local runtime</strong><small>{connected ? modelCount + " model" + (modelCount === 1 ? "" : "s") + " available" : "Not connected"}</small></div>
          </div>
          <small className="tagline">A workspace built around your AI.</small>
        </div>
      </aside>

      <main className="main-panel">
        <header className="topbar">
          <div className="breadcrumb"><span>Conversations</span><b>/</b><strong>{conversations.find((item) => item.id === activeConversationId)?.title || "New conversation"}</strong></div>
          <div className="controls">
            <div className={"connection " + (connected ? "connected" : "")}>
              <span />{connected ? "Connected" : checking ? "Checking" : "Offline"}
            </div>
            <button className="refresh" onClick={refreshConnection} disabled={checking} title="Refresh connection" aria-label="Refresh connection">↻</button>
            <select value={model} onChange={(event) => setModel(event.target.value)} disabled={!connected || !modelCount || sending}>
              {modelCount === 0 && <option value="">No models available</option>}
              {connection.models.map((item) => <option key={item.id} value={item.id}>{item.id}</option>)}
            </select>
          </div>
        </header>

        <section className="chat-area">
          {messages.length === 0 ? (
            <div className="welcome">
              <div className="welcome-mark">◈</div>
              <p className="eyebrow">YOUR LOCAL AI WORKSPACE</p>
              <h1>What are we working on?</h1>
              <p className="welcome-copy">Start a conversation with a model running on your computer.</p>
              {!connected && (
                <div className="connection-help">
                  <strong>Model server not connected</strong>
                  <p>Start the local server in LM Studio, then refresh the connection.</p>
                  {connection.message && <small>{connection.message}</small>}
                </div>
              )}
            </div>
          ) : (
            <div className="message-list">
              {messages.map((item) => (
                <article className={"message " + item.role} key={item.id}>
                  <div className="avatar">{item.role === "user" ? "Y" : "◈"}</div>
                  <div className="message-body">
                    <div className="message-heading">
                      <div className="message-author">{item.role === "user" ? "You" : "Assistant"}</div>
                      <button className="copy-button" type="button" onClick={() => copyText(item.content)} disabled={!item.content}>Copy</button>
                    </div>
                    <div className="message-content">{item.content || (sending && item.role === "assistant" ? "Waiting for response…" : "")}</div>
                    {item.role === "assistant" && <ResponseMetrics metrics={item.metrics} />}
                  </div>
                </article>
              ))}
              <div ref={bottomRef} />
            </div>
          )}
        </section>

        <form className="composer-wrap" onSubmit={sendMessage}>
          <div className="composer">
            <textarea
              ref={inputRef}
              value={draft}
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && !event.shiftKey) {
                  event.preventDefault();
                  sendMessage();
                }
              }}
              placeholder="Message your local AI…"
              rows={2}
              disabled={sending}
            />
            <div className="composer-footer">
              <span>Enter to send · Shift + Enter for a new line</span>
              <div className="composer-actions">
                <button className="paste-button" type="button" onClick={pasteText} disabled={sending} title="Paste from clipboard">Paste</button>
                {sending
                  ? <button className="send-button stop" type="button" onClick={() => abortRef.current?.abort()} title="Stop response">■</button>
                  : <button className="send-button" type="submit" disabled={!draft.trim() || !connected || !model} title="Send message">↑</button>}
              </div>
            </div>
          </div>
          {clipboardMessage && <p className="clipboard-status">{clipboardMessage}</p>}
          <p className="privacy-note">Your messages are sent to the model server running on your own machine. Conversations are saved locally.</p>
        </form>
      </main>
    </div>
  );
}
