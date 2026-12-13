import { Chat, LMStudioClient } from "@lmstudio/sdk";

const chat = Chat.from([
  { role: "system", content: "Use the configured tools when needed." },
  { role: "user", content: "Check the project files." },
]);
if (chat.getLength() !== 2) {
  throw new Error("LM Studio SDK Chat input conversion is unavailable.");
}

const client = new LMStudioClient({ baseUrl: "ws://127.0.0.1:1234" });
if (typeof client.llm?.model !== "function") {
  throw new Error("LM Studio SDK LLM namespace is unavailable.");
}
if (typeof client.plugins?.pluginTools !== "function") {
  throw new Error("LM Studio SDK plugin tool sessions are unavailable.");
}
if (typeof client[Symbol.asyncDispose] !== "function") {
  throw new Error("LM Studio SDK async cleanup is unavailable.");
}
await client[Symbol.asyncDispose]();
process.stdout.write("LM Studio SDK API smoke test passed.\n");
