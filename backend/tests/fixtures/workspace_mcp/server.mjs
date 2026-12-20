import readline from 'node:readline';
import { handleWorkspaceTool, listWorkspaceTools } from './workspace.mjs';

const SERVER_INFO = Object.freeze({ name: 'ai-workspace-workspace', version: '1.1.0' });
const MODERN_PROTOCOL = '2026-07-28';
const LEGACY_PROTOCOLS = new Set(['2025-11-25', '2025-06-18', '2025-03-26']);
const MAX_JSONRPC_LINE_CHARS = 1_048_576;
const inFlightRequests = new Map();

let protocolMode = 'unknown';
let initialized = false;
let shuttingDown = false;

function isRequestId(value) {
  return typeof value === 'string'
    || (typeof value === 'number' && Number.isSafeInteger(value));
}

function safeErrorMessage(error) {
  if (typeof error === 'string' && error.trim()) return error.trim();
  if (error && typeof error === 'object') {
    if (typeof error.message === 'string' && error.message.trim()) return error.message.trim();
    if (typeof error.code === 'string' && error.code.trim()) {
      return 'The MCP request failed (' + error.code.trim() + ').';
    }
    if (typeof error.name === 'string' && error.name.trim()) {
      return 'The MCP request failed (' + error.name.trim() + ').';
    }
  }
  return 'The MCP request failed with an unexpected internal error.';
}

function send(payload) {
  const line = JSON.stringify(payload);
  if (typeof line !== 'string' || line.length > MAX_JSONRPC_LINE_CHARS) {
    throw new Error('The MCP response exceeded the protocol message limit.');
  }
  process.stdout.write(line + '\n');
}

function sendError(id, code, message, data) {
  const error = { code, message };
  if (data !== undefined) error.data = data;
  send({ jsonrpc: '2.0', id: isRequestId(id) ? id : null, error });
}

function sendResult(id, result) {
  const payload = protocolMode === 'modern'
    ? { ...result, resultType: 'complete' }
    : result;
  send({ jsonrpc: '2.0', id, result: payload });
}

function abortReason(signal) {
  if (signal?.reason instanceof Error) return signal.reason;
  const error = new Error('The client cancelled this MCP request.');
  error.name = 'AbortError';
  return error;
}

async function handleNotification(method, params) {
  if (method === 'notifications/initialized') {
    initialized = true;
    return;
  }

  if (method === 'notifications/cancelled') {
    const requestId = params?.requestId;
    if (isRequestId(requestId)) {
      const controller = inFlightRequests.get(requestId);
      if (controller && !controller.signal.aborted) {
        const reason = new Error(
          typeof params?.reason === 'string' && params.reason.trim()
            ? params.reason.trim().slice(0, 500)
            : 'The client cancelled this MCP request.',
        );
        reason.name = 'AbortError';
        controller.abort(reason);
      }
    }
  }
}

async function handleRequest(message) {
  const id = message.id;
  const method = message.method;
  const params = message.params && typeof message.params === 'object' && !Array.isArray(message.params)
    ? message.params
    : {};

  if (!isRequestId(id)) {
    sendError(id, -32600, 'Invalid JSON-RPC request ID.');
    return;
  }
  if (inFlightRequests.has(id)) {
    sendError(id, -32600, 'A request with this ID is already running.');
    return;
  }

  const controller = new AbortController();
  inFlightRequests.set(id, controller);

  try {
    switch (method) {
      case 'server/discover': {
        const metadata = params._meta && typeof params._meta === 'object' ? params._meta : {};
        const requestedVersion = metadata['io.modelcontextprotocol/protocolVersion'];
        if (requestedVersion && requestedVersion !== MODERN_PROTOCOL) {
          sendError(id, -32022, 'No mutually supported modern protocol version.', {
            supported: [MODERN_PROTOCOL],
          });
          return;
        }
        protocolMode = 'modern';
        initialized = true;
        send({
          jsonrpc: '2.0',
          id,
          result: {
            resultType: 'complete',
            supportedVersions: [MODERN_PROTOCOL],
            capabilities: { tools: { listChanged: false } },
            serverInfo: SERVER_INFO,
          },
        });
        return;
      }

      case 'initialize': {
        const requested = params.protocolVersion;
        const protocolVersion = LEGACY_PROTOCOLS.has(requested) ? requested : '2025-11-25';
        protocolMode = 'legacy';
        initialized = false;
        send({
          jsonrpc: '2.0',
          id,
          result: {
            protocolVersion,
            capabilities: { tools: { listChanged: false } },
            serverInfo: SERVER_INFO,
          },
        });
        return;
      }

      case 'ping':
        sendResult(id, {});
        return;

      case 'tools/list': {
        if (!initialized) {
          sendError(id, -32002, 'The MCP connection has not completed initialization.');
          return;
        }
        const tools = await listWorkspaceTools();
        if (controller.signal.aborted) return;
        sendResult(id, { tools });
        return;
      }

      case 'tools/call': {
        if (!initialized) {
          sendError(id, -32002, 'The MCP connection has not completed initialization.');
          return;
        }
        const name = params.name;
        const args = params.arguments === undefined ? {} : params.arguments;
        if (typeof name !== 'string' || !name.trim()) {
          sendError(id, -32602, 'Tool name must be a non-empty string.');
          return;
        }
        if (!args || typeof args !== 'object' || Array.isArray(args)) {
          sendError(id, -32602, 'Tool arguments must be a JSON object.');
          return;
        }
        const result = await handleWorkspaceTool(name, args, { signal: controller.signal });
        if (controller.signal.aborted) return;
        if (!result || typeof result !== 'object' || !Array.isArray(result.content)) {
          sendResult(id, {
            isError: true,
            content: [{ type: 'text', text: 'The Workspace MCP tool returned an invalid result.' }],
          });
          return;
        }
        sendResult(id, result);
        return;
      }

      case 'resources/list':
        sendResult(id, { resources: [] });
        return;

      case 'prompts/list':
        sendResult(id, { prompts: [] });
        return;

      default:
        sendError(id, -32601, 'Method not found.');
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    sendResult(id, {
      isError: true,
      content: [{ type: 'text', text: safeErrorMessage(error) }],
    });
  } finally {
    if (inFlightRequests.get(id) === controller) inFlightRequests.delete(id);
  }
}

async function handleMessage(message) {
  if (!message || typeof message !== 'object' || Array.isArray(message)
    || message.jsonrpc !== '2.0' || typeof message.method !== 'string') {
    if (message && typeof message === 'object' && Object.hasOwn(message, 'id')) {
      sendError(message.id, -32600, 'Invalid JSON-RPC request.');
    }
    return;
  }

  if (!Object.hasOwn(message, 'id')) {
    await handleNotification(message.method, message.params);
    return;
  }

  await handleRequest(message);
}

function stopOutstandingRequests(reason) {
  if (shuttingDown) return;
  shuttingDown = true;
  for (const controller of inFlightRequests.values()) {
    if (!controller.signal.aborted) controller.abort(reason);
  }
}

const input = readline.createInterface({
  input: process.stdin,
  crlfDelay: Infinity,
  terminal: false,
});

process.stderr.write('AI Workspace Workspace MCP 1.1.0 ready on stdio.\n');

input.on('line', line => {
  if (shuttingDown || !line.trim()) return;
  if (line.length > MAX_JSONRPC_LINE_CHARS) {
    sendError(null, -32600, 'The incoming MCP message exceeded the protocol message limit.');
    return;
  }
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    sendError(null, -32700, 'Parse error.');
    return;
  }
  void handleMessage(message).catch(error => {
    process.stderr.write('[Workspace MCP protocol error] ' + safeErrorMessage(error) + '\n');
    if (message && typeof message === 'object' && isRequestId(message.id)) {
      try {
        sendError(message.id, -32603, 'The MCP server encountered an internal protocol error.');
      } catch {
        stopOutstandingRequests(new Error('The MCP output stream is unavailable.'));
      }
    }
  });
});

input.on('close', () => {
  stopOutstandingRequests(new Error('The MCP input stream closed.'));
});

process.on('SIGINT', () => {
  stopOutstandingRequests(new Error('The MCP server received SIGINT.'));
  input.close();
});

process.on('SIGTERM', () => {
  stopOutstandingRequests(new Error('The MCP server received SIGTERM.'));
  input.close();
});
