import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createInterface } from 'node:readline';
import { mkdtemp, mkdir, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const projectRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('real stdio server negotiates modern discovery and dynamic tool listing/calls', { timeout: 10000 }, async () => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'workspace-mcp-protocol-'));
  const workspace = path.join(root, 'workspace');
  const data = path.join(root, 'data');
  const settingsPath = path.join(data, 'workspace-settings.json');
  await mkdir(workspace, { recursive: true });
  await mkdir(data, { recursive: true });
  await writeFile(path.join(workspace, 'search-target.txt'), 'protocol marker line\nsearch integration works\n');
  const settings = {
    schemaVersion: 2,
    accessMode: 'restricted',
    allowedRoot: workspace,
    workspaceRoot: workspace,
    permissionMode: 'safe',
    maxReadLines: 100,
    maxReadChars: 8000,
  };
  await writeFile(settingsPath, JSON.stringify(settings));

  const child = spawn(process.execPath, [path.join(projectRoot, 'server.mjs')], {
    cwd: projectRoot,
    env: {
      ...process.env,
      WORKSPACE_ROOT: workspace,
      WORKSPACE_MCP_SETTINGS_PATH: settingsPath,
      AI_WORKSPACE_DATA_DIR: data,
    },
    stdio: ['pipe', 'pipe', 'ignore'],
  });
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity });
  const iterator = lines[Symbol.asyncIterator]();
  const request = async (message) => {
    child.stdin.write(JSON.stringify(message) + '\n');
    const next = await iterator.next();
    assert.equal(next.done, false, 'MCP server closed stdout before replying');
    return JSON.parse(next.value);
  };

  try {
    const discovery = await request({
      jsonrpc: '2.0',
      id: 1,
      method: 'server/discover',
      params: {
        _meta: {
          'io.modelcontextprotocol/protocolVersion': '2026-07-28',
          'io.modelcontextprotocol/clientInfo': { name: 'AI Workspace', version: 'test' },
          'io.modelcontextprotocol/clientCapabilities': {},
        },
      },
    });
    assert.equal(discovery.result?.resultType, 'complete');
    assert.deepEqual(discovery.result?.supportedVersions, ['2026-07-28']);
    assert.deepEqual(discovery.result?.capabilities?.tools, { listChanged: false });

    const modernMeta = {
      'io.modelcontextprotocol/protocolVersion': '2026-07-28',
      'io.modelcontextprotocol/clientInfo': { name: 'AI Workspace', version: 'test' },
      'io.modelcontextprotocol/clientCapabilities': {},
    };
    const safeList = await request({
      jsonrpc: '2.0', id: 2, method: 'tools/list', params: { _meta: modernMeta },
    });
    assert.equal(safeList.result?.resultType, 'complete');
    assert.deepEqual(
      safeList.result.tools.map(tool => tool.name),
      ['read', 'search', 'web_search'],
    );

    settings.permissionMode = 'operator';
    await writeFile(settingsPath, JSON.stringify(settings));
    const operatorList = await request({
      jsonrpc: '2.0', id: 3, method: 'tools/list', params: { _meta: modernMeta },
    });
    assert.equal(operatorList.result?.resultType, 'complete');
    assert.deepEqual(
      operatorList.result.tools.map(tool => tool.name),
      ['read', 'search', 'edit', 'web_search'],
    );

    const searchResult = await request({
      jsonrpc: '2.0', id: 4, method: 'tools/call',
      params: { name: 'search', arguments: { query: 'protocol marker' }, _meta: modernMeta },
    });
    assert.equal(searchResult.result?.resultType, 'complete');
    assert.equal(searchResult.result?.isError, undefined);
    assert.match(searchResult.result.content[0].text, /search-target\.txt:1: protocol marker line/);
  } finally {
    child.stdin.end();
    lines.close();
    await once(child, 'exit');
    await rm(root, { recursive: true, force: true });
  }
});
