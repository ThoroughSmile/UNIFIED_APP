import readline from 'node:readline';
import { handleWorkspaceTool, listWorkspaceTools } from './workspace.mjs';

const SERVER_INFO = { name: 'ai-workspace-workspace', version: '1.0.0' };
const SUPPORTED_PROTOCOLS = new Set(['2025-11-25', '2025-06-18', '2025-03-26']);

function send(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
}
function fail(id, code, message) {
  send({ jsonrpc: '2.0', id, error: { code, message } });
}

const inFlightRequests = new Map();

async function handle(message) {
  if (!message || message.jsonrpc !== '2.0' || typeof message.method !== 'string') {
    if (message && Object.hasOwn(message, 'id')) fail(message.id, -32600, 'Invalid JSON-RPC request.');
    return;
  }
  const { id, method, params = {} } = message;
  if (!Object.hasOwn(message, 'id')) {
    if (method === 'notifications/cancelled') {
      const requestId = params?.requestId;
      inFlightRequests.get(requestId)?.abort(
        new Error(String(params?.reason || 'The client cancelled this MCP request.')),
      );
    }
    return;
  }
  if (inFlightRequests.has(id)) {
    fail(id, -32600, 'A request with this ID is already running.');
    return;
  }

  const controller = new AbortController();
  inFlightRequests.set(id, controller);
  try {
    switch (method) {
      case 'server/discover':
        fail(id, -32601, 'Method not found.');
        return;
      case 'initialize': {
        const requested = params.protocolVersion;
        const protocolVersion = SUPPORTED_PROTOCOLS.has(requested) ? requested : '2025-11-25';
        send({
          jsonrpc: '2.0', id,
          result: {
            protocolVersion,
            capabilities: { tools: { listChanged: false } },
            serverInfo: SERVER_INFO,
          },
        });
        return;
      }
      case 'ping':
        send({ jsonrpc: '2.0', id, result: {} });
        return;
      case 'tools/list':
        send({ jsonrpc: '2.0', id, result: { tools: await listWorkspaceTools() } });
        return;
      case 'tools/call': {
        const result = await handleWorkspaceTool(
          params?.name,
          params?.arguments ?? {},
          { signal: controller.signal },
        );
        send({ jsonrpc: '2.0', id, result });
        return;
      }
      case 'resources/list':
        send({ jsonrpc: '2.0', id, result: { resources: [] } });
        return;
      case 'prompts/list':
        send({ jsonrpc: '2.0', id, result: { prompts: [] } });
        return;
      default:
        fail(id, -32601, 'Method not found.');
    }
  } catch (error) {
    send({
      jsonrpc: '2.0', id,
      result: { isError: true, content: [{ type: 'text', text: error?.message || String(error) }] },
    });
  } finally {
    if (inFlightRequests.get(id) === controller) inFlightRequests.delete(id);
  }
}
const input = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
process.stderr.write('AI Workspace Workspace MCP ready. Tools: read, search, edit, web_search.\n');
for await (const line of input) {
  if (!line.trim()) continue;
  let message;
  try { message = JSON.parse(line); }
  catch { fail(null, -32700, 'Parse error.'); continue; }
  void handle(message);
}
