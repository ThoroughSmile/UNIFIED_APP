import test from "node:test";
import assert from "node:assert/strict";
import { parseSseFrame, consumeSse } from "./sse.js";
import { executeChatStream, ChatStreamError } from "./chatStream.js";

const encoder = new TextEncoder();

function responseFromChunks(chunks) {
  return new Response(new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  }), { status: 200, headers: { "Content-Type": "text/event-stream" } });
}

test("parses standard JSON events and named-event fallback", () => {
  assert.deepEqual(parseSseFrame('data: {"type":"delta","content":"hi"}'), {
    type: "delta", content: "hi",
  });
  assert.deepEqual(parseSseFrame('event: heartbeat\ndata: {"stage":"prefill"}'), {
    stage: "prefill",
    type: "heartbeat",
  });
  assert.equal(parseSseFrame(": keepalive"), null);
});

test("consumes split frames and UTF-8 characters across network chunks", async () => {
  const all = encoder.encode('data: {"type":"delta","content":"café"}\r\n\r\ndata: {"type":"done"}\r\n\r\n');
  const cut = all.indexOf(0xC3) + 1;
  const chunks = [all.slice(0, cut), all.slice(cut, cut + 4), all.slice(cut + 4)];
  const response = new Response(new ReadableStream({
    start(controller) {
      chunks.forEach((chunk) => controller.enqueue(chunk));
      controller.close();
    },
  }), { status: 200 });
  const events = [];
  await consumeSse(response, (event) => events.push(event));
  assert.equal(events.length, 2);
  assert.equal(events[0].content, "café");
  assert.equal(events[1].type, "done");
});

test("joins multiline data fields before JSON parsing", () => {
  assert.deepEqual(parseSseFrame('data: {"type":\ndata: "delta"}'), { type: "delta" });
  assert.throws(() => parseSseFrame('data: {"type":\ndata: }'), /malformed event data/);
});

test("reasoning is not counted as visible answer output", async () => {
  const events = [
    { type: "reasoning", content: "internal" },
    { type: "delta", content: "visible" },
    { type: "metrics", metrics: { output_tokens_per_second: 12 } },
    { type: "done" },
  ];
  const response = responseFromChunks(events.map((event) => "data: " + JSON.stringify(event) + "\n\n"));
  let observedAnswer = "";
  const result = await executeChatStream({
    url: "/chat",
    payload: {},
    fetchImpl: async () => response,
    onAnswer: (answer) => { observedAnswer = answer; },
  });
  assert.equal(observedAnswer, "visible");
  assert.equal(result.reasoning, "internal");
  assert.ok(result.firstVisibleMs >= result.firstGeneratedMs);
  assert.equal(result.streamCompleted, true);
});

test("replacement events replace earlier streamed fragments", async () => {
  const events = [
    { type: "delta", content: "diagnostic fragment" },
    { type: "replace", content: "The real answer." },
    { type: "done" },
  ];
  const response = responseFromChunks(events.map((event) => "data: " + JSON.stringify(event) + "\n\n"));
  const updates = [];
  const result = await executeChatStream({
    url: "/chat",
    payload: {},
    fetchImpl: async () => response,
    onAnswer: (answer, info) => updates.push({ answer, replace: info.replace }),
  });
  assert.equal(result.answer, "The real answer.");
  assert.deepEqual(updates.map((item) => item.replace), [false, true]);
});

test("rejects completion events with no visible answer text", async () => {
  const events = [
    { type: "reasoning", content: "hidden only" },
    { type: "done" },
  ];
  const response = responseFromChunks(events.map((event) => "data: " + JSON.stringify(event) + "\n\n"));
  await assert.rejects(
    executeChatStream({ url: "/chat", payload: {}, fetchImpl: async () => response }),
    /without producing visible answer text/,
  );
});

test("fails on a visible-output timeout instead of waiting indefinitely", async () => {
  const emptyStream = new ReadableStream({ start() {} });
  await assert.rejects(
    executeChatStream({
      url: "/chat",
      payload: {},
      fetchImpl: async () => new Response(emptyStream, { status: 200 }),
      noVisibleAnswerTimeoutMs: 30,
      pollIntervalMs: 3,
    }),
    (error) => error instanceof ChatStreamError && error.timedOut === true,
  );
});
