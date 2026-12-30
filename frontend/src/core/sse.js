/** Strict Server-Sent Events reader for Workspace's streamed chat protocol. */

export function parseSseFrame(frame) {
  const dataLines = [];
  let namedEvent = "";
  for (const line of String(frame).split(/\r\n|\n|\r/)) {
    if (!line || line.startsWith(":")) continue;
    const separator = line.indexOf(":");
    const field = separator < 0 ? line : line.slice(0, separator);
    let value = separator < 0 ? "" : line.slice(separator + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "data") dataLines.push(value);
    else if (field === "event") namedEvent = value;
  }
  if (!dataLines.length) return null;

  const raw = dataLines.join("\n");
  if (raw === "[DONE]") return { type: "done" };
  let event;
  try {
    event = JSON.parse(raw);
  } catch {
    throw new Error("The model stream contained malformed event data: " + raw.slice(0, 240));
  }
  if (!event || typeof event !== "object" || Array.isArray(event)) {
    throw new Error("The model stream event must be a JSON object.");
  }
  if (typeof event.type !== "string" || !event.type) {
    if (namedEvent) event.type = namedEvent;
    else throw new Error("The model stream event is missing its event type.");
  }
  return event;
}

export async function consumeSse(response, onEvent, { signal } = {}) {
  if (!response || !response.body || typeof response.body.getReader !== "function") {
    throw new Error("The chat response did not include a readable event stream.");
  }
  if (typeof onEvent !== "function") throw new TypeError("onEvent must be a function.");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let dispatched = 0;
  let finished = false;
  const cancelReader = () => { void reader.cancel().catch(() => {}); };
  signal?.addEventListener("abort", cancelReader, { once: true });

  const dispatch = async (block) => {
    if (!block.trim()) return;
    const event = parseSseFrame(block);
    if (event) {
      dispatched += 1;
      await onEvent(event);
    }
  };

  try {
    while (true) {
      const { value, done } = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      const frames = buffer.split(/\r\n\r\n|\n\n|\r\r/);
      buffer = frames.pop() || "";
      for (const frame of frames) await dispatch(frame);
      if (done) {
        if (buffer.trim()) await dispatch(buffer);
        finished = true;
        break;
      }
    }
  } finally {
    signal?.removeEventListener("abort", cancelReader);
    if (!finished) cancelReader();
    try { reader.releaseLock(); } catch { /* the stream was already cancelled */ }
  }
  return dispatched;
}
