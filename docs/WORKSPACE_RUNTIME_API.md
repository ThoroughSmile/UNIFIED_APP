# Workspace Runtime API (`workspace_runtime_v1`)

Version 1 is the engine-neutral local inference contract used by Workspace. A custom engine package implements this API directly. It does not need to imitate OpenAI endpoints, response IDs, chat-completion objects, or server authentication.

## Local process model

Workspace installs a user-selected ZIP package, verifies its manifest and SHA-256 file inventory, downloads any manifest-declared pinned assets, then starts the declared executable. The backend selects an unused loopback port and supplies the chosen model path and other package-declared launch placeholders. The UI does not expose paths, executable names, command-line flags, ports, server URLs, or tokens.

The server must bind only to loopback. The host process is owned and stopped by Workspace. Model files remain in the user's Workspace model folder.

## Discovery

All routes below are served from the locally selected runtime base address.

### GET /workspace/v1/health

Returns process and protocol health.

```json
{
  "status": "ok",
  "protocol": "workspace_runtime_v1",
  "protocol_version": 1
}
```

### GET /workspace/v1/capabilities

Declares the operations actually supported by the engine:

```json
{
  "protocol": "workspace_runtime_v1",
  "protocol_version": 1,
  "tasks": ["chat", "embeddings"],
  "input_modalities": ["text", "image"],
  "output_modalities": ["text", "vector"],
  "streaming": true,
  "tool_calling": false,
  "native_timing": true,
  "timing_precision": "engine_native",
  "chat_options": ["temperature", "max_output_tokens", "seed"],
  "model_load_options": ["context_length", "threads"]
}
```

Capabilities and option names are engine-declared, not imposed by a fixed OpenAI parameter list. Workspace sends only the chat settings the engine declares. Tool schemas are offered only when tool_calling is true.

### GET /workspace/v1/models

Returns a models array. Each model may declare id, name, type, format, loaded, max_context_length, supported input/output modalities, and model-specific capabilities and metadata.

## Inference

### POST /workspace/v1/infer

Request:

```json
{
  "task": "chat",
  "model": "models/example.gguf",
  "input": {
    "messages": [
      {"role": "user", "content": "Hello"}
    ]
  },
  "parameters": {
    "temperature": 0.2,
    "max_output_tokens": 256
  },
  "stream": true
}
```

The task, input, and parameters objects are intentionally extensible. Chat is one task, not the whole API. Engines can advertise tasks such as embeddings, reranking, classification, transcription, image generation, or other inference capabilities and define their own structured input and parameter fields.

For stream=false, return a JSON object such as:

```json
{
  "model": "models/example.gguf",
  "output": {"text": "Hello."},
  "finish_reason": "stop",
  "usage": {"prompt_tokens": 4, "completion_tokens": 2}
}
```

For stream=true, return server-sent events. Version 1 event types include:

- progress: phase, progress value, and whether the value is estimated.
- reasoning_delta and text_delta: incremental reasoning and user-visible text.
- tool_call or tool_call_requested: a tool name, call ID, and structured argument object.
- usage: token counts and optional engine-native timing details.
- finished: final output, finish reason, and usage.
- error: a structured inference error.
- done: end of stream.

Additional event types are passed through as provider events rather than rejected because they are absent from a chat-completions schema.

When tool calling is advertised, input.tools uses the neutral shape:

```json
[
  {
    "name": "lookup",
    "description": "Look up a value.",
    "input_schema": {
      "type": "object",
      "properties": {"query": {"type": "string"}},
      "required": ["query"]
    }
  }
]
```

The engine emits a tool_call event with call_id, tool, and arguments. Workspace executes approved tools and returns their results in the following chat request. Engines that do not advertise tool_calling never receive tool definitions.

When reporting timings, include prompt_ms, predicted_ms, prompt_per_second, and predicted_per_second under usage.timings when available. Set timing_precision to engine_native only for native measurements. A time-to-first-token estimate must be labelled first_token_estimate.

## Custom package format

A ZIP file selected by the user contains a root workspace-runtime.json and every file listed by its files SHA-256 inventory. The manifest declares:

- package identity, version, platform, protocol, and display name;
- executable path and argument template;
- accepted model file extensions and maximum context length;
- backend and engine-declared capabilities;
- optional immutable, revision-pinned assets, including exact file lists and required SHA-256 values;
- relative file paths, sizes, and SHA-256 hashes.

Launch placeholders are resolved by Workspace, including {package}, {model_path}, {model_id}, {host}, {port}, {context_length}, {threads}, and {asset:ASSET_ID}. Packages may use literal arguments or the placeholders they declare.

Workspace rejects path traversal, symbolic links, duplicate ZIP paths, unsupported platforms/protocols, invalid executables, unsafe asset declarations, and file hash/size mismatches. Asset downloads are staged and verified before installation.

## Optional compatibility bridges

A package may declare openai_compatible when that is the only interface it provides. Workspace retains its OpenAI-compatible adapter as a bridge for such engines and for the bundled llama.cpp CPU runtime. It is an optional transport adapter, not the contract required of custom engines.
