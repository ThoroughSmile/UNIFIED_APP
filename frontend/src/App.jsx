import { useCallback, useEffect, useRef, useState } from "react";

function makeId() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2);
}

export default function App() {
  const [connection, setConnection] = useState({ state: "checking", models: [], message: "" });
  const [model, setModel] = useState("");
  const [messages, setMessages] = useState([]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [checking, setChecking] = useState(false);
  const abortRef = useRef(null);
  const bottomRef = useRef(null);
  const inputRef = useRef(null);

  const refreshConnection = useCallback(async () => {
    setChecking(true);
    try {
      const response = await fetch("/api/status");
      if (!response.ok) throw new Error("Workspace API returned HTTP " + response.status);
      const data = await response.json();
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

  useEffect(() => { refreshConnection(); }, [refreshConnection]);
  useEffect(() => { bottomRef.current?.scrollIntoView({ behavior: "smooth" }); }, [messages]);

  function updateAssistant(id, updater) {
    setMessages((current) => current.map((item) =>
      item.id === id ? { ...item, ...updater(item) } : item
    ));
  }

  async function sendMessage(event) {
    event?.preventDefault();
    const content = draft.trim();
    if (!content || !model || sending || connection.state !== "connected") return;

    const userMessage = { id: makeId(), role: "user", content };
    const assistantMessage = { id: makeId(), role: "assistant", content: "" };
    const conversation = [...messages, userMessage];
    setMessages([...conversation, assistantMessage]);
    setDraft("");
    setSending(true);

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const response = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model,
          messages: conversation.map(({ role, content: text }) => ({ role, content: text })),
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
        const event = JSON.parse(raw);
        if (event.type === "delta" && event.content) {
          updateAssistant(assistantMessage.id, (item) => ({ content: item.content + event.content }));
        } else if (event.type === "error") {
          throw new Error(event.message || "The model server reported an error.");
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
        updateAssistant(assistantMessage.id, (item) => ({
          content: item.content
            ? item.content + "\n\n[Connection error: " + error.message + "]"
            : "I couldn't complete that request. " + error.message,
        }));
      }
    } finally {
      abortRef.current = null;
      setSending(false);
      inputRef.current?.focus();
    }
  }

  function newConversation() {
    abortRef.current?.abort();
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

        <button className="new-chat" onClick={newConversation} type="button">
          <span>＋</span> New conversation
        </button>

        <div className="section-label">CONVERSATIONS</div>
        {messages.length > 0
          ? <div className="conversation-item active">▤ <span>Current conversation</span></div>
          : <p className="empty-sidebar">Your conversations will appear here.</p>}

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
          <div className="breadcrumb"><span>Conversations</span><b>/</b><strong>New conversation</strong></div>
          <div className="controls">
            <div className={"connection " + (connected ? "connected" : "")}>
              <span />{connected ? "Connected" : checking ? "Checking" : "Offline"}
            </div>
            <button className="refresh" onClick={refreshConnection} disabled={checking} title="Refresh connection" aria-label="Refresh connection">↻</button>
            <select value={model} onChange={(event) => setModel(event.target.value)} disabled={!connected || !modelCount}>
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
                    <div className="message-author">{item.role === "user" ? "You" : "Assistant"}</div>
                    <div className="message-content">{item.content || (sending && item.role === "assistant" ? "Thinking…" : "")}</div>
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
              {sending
                ? <button className="send-button stop" type="button" onClick={() => abortRef.current?.abort()} title="Stop response">■</button>
                : <button className="send-button" type="submit" disabled={!draft.trim() || !connected || !model} title="Send message">↑</button>}
            </div>
          </div>
          <p className="privacy-note">Your messages are sent to the model server running on your own machine.</p>
        </form>
      </main>
    </div>
  );
}
