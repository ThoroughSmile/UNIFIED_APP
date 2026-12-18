import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { handleWorkspaceTool, listWorkspaceTools } from '../workspace.mjs';

async function fixture(t, permissionMode = 'safe') {
  const root = await mkdtemp(path.join(os.tmpdir(), 'workspace-mcp-'));
  const data = path.join(root, 'app-data');
  const workspace = path.join(root, 'workspace');
  await mkdir(workspace);
  await writeFile(path.join(workspace, 'sample.txt'), 'alpha\nbeta target\ngamma\n');
  process.env.WORKSPACE_ROOT = workspace;
  process.env.WORKSPACE_MCP_SETTINGS_PATH = path.join(data, 'workspace-settings.json');
  process.env.AI_WORKSPACE_DATA_DIR = data;
  const settings = {
    schemaVersion: 2, accessMode: 'restricted', permissionMode,
    workspaceRoot: workspace, allowedRoot: workspace,
    maxReadLines: 500, maxReadChars: 32000,
  };
  await mkdir(data, { recursive: true });
  await writeFile(process.env.WORKSPACE_MCP_SETTINGS_PATH, JSON.stringify(settings));
  t.after(async () => {
    delete process.env.WORKSPACE_ROOT;
    delete process.env.WORKSPACE_MCP_SETTINGS_PATH;
    delete process.env.AI_WORKSPACE_DATA_DIR;
    await rm(root, { recursive: true, force: true });
  });
  return { root, workspace };
}

test('read supports line ranges and focused context excerpts', async t => {
  const { workspace } = await fixture(t);
  const ranged = await handleWorkspaceTool('read', { path: 'sample.txt', start_line: 2, end_line: 3 });
  assert.match(ranged.content[0].text, /beta target/);
  const focused = await handleWorkspaceTool('read', { path: 'sample.txt', query: 'target', context_lines: 1 });
  assert.match(focused.content[0].text, /Focused results/);
  assert.match(focused.content[0].text, /gamma/);
  assert.equal(focused.isError, undefined);
});

test('search returns file path, matching line number and content', async t => {
  await fixture(t);
  const result = await handleWorkspaceTool('search', { query: 'beta target' });
  assert.match(result.content[0].text, /sample\.txt:2: beta target/);
});

test('restricted paths cannot escape selected folder', async t => {
  const { root } = await fixture(t);
  const result = await handleWorkspaceTool('read', { path: path.join(root, 'outside.txt') });
  assert.equal(result.isError, true);
  assert.match(result.content[0].text, /outside the selected restricted folder/);
});

test('edit refuses modifications in Safe Mode and works in Operator Mode', async t => {
  const { workspace } = await fixture(t, 'safe');
  const denied = await handleWorkspaceTool('edit', { path: 'new.txt', operation: 'create', content: 'hello' });
  assert.equal(denied.isError, true);
  assert.match(denied.content[0].text, /Safe Mode/);

  const settings = JSON.parse(await readFile(process.env.WORKSPACE_MCP_SETTINGS_PATH, 'utf8'));
  settings.permissionMode = 'operator';
  await writeFile(process.env.WORKSPACE_MCP_SETTINGS_PATH, JSON.stringify(settings));
  const created = await handleWorkspaceTool('edit', { path: 'new.txt', operation: 'create', content: 'hello' });
  assert.equal(created.isError, undefined);
  assert.equal(await readFile(path.join(workspace, 'new.txt'), 'utf8'), 'hello');
});


test('Safe Mode hides edit from the MCP tool inventory; Operator Mode exposes it', async t => {
  await fixture(t, 'safe');
  const safeTools = await listWorkspaceTools();
  assert.deepEqual(safeTools.map(tool => tool.name), ['read', 'search', 'web_search']);

  const settings = JSON.parse(await readFile(process.env.WORKSPACE_MCP_SETTINGS_PATH, 'utf8'));
  settings.permissionMode = 'operator';
  await writeFile(process.env.WORKSPACE_MCP_SETTINGS_PATH, JSON.stringify(settings));
  const operatorTools = await listWorkspaceTools();
  assert.deepEqual(operatorTools.map(tool => tool.name), ['read', 'search', 'edit', 'web_search']);
});

test('plain reads remain compact while explicit reads use configured limits', async t => {
  const { workspace } = await fixture(t, 'safe');
  const lines = Array.from({ length: 240 }, (_, index) => 'line ' + (index + 1)).join('\n');
  await writeFile(path.join(workspace, 'large.txt'), lines);
  const compact = await handleWorkspaceTool('read', { path: 'large.txt' });
  assert.match(compact.content[0].text, /Lines 1-100 of (?:240|at least 100)/);
  assert.match(compact.content[0].text, /next line is 101/);
  const explicit = await handleWorkspaceTool('read', { path: 'large.txt', start_line: 120, end_line: 125 });
  assert.match(explicit.content[0].text, /Lines 120-125 of (?:240|at least 125)/);
  assert.match(explicit.content[0].text, /line 125/);
});

test('exact repeated focused reads are stopped after two responses', async t => {
  const { workspace } = await fixture(t);
  await writeFile(path.join(workspace, 'repeat.txt'), 'one\ntarget line\nthree\n');
  const args = { path: 'repeat.txt', query: 'target', context_lines: 1 };
  const first = await handleWorkspaceTool('read', args);
  const second = await handleWorkspaceTool('read', args);
  const third = await handleWorkspaceTool('read', args);
  assert.equal(first.isError, undefined);
  assert.equal(second.isError, undefined);
  assert.equal(third.isError, true);
  assert.match(third.content[0].text, /already been returned twice/);
});

test('search reports a filename match without reading its contents', async t => {
  const { workspace } = await fixture(t);
  await writeFile(path.join(workspace, 'unique-project-marker.txt'), '\u0000binary content');
  const result = await handleWorkspaceTool('search', { query: 'unique-project-marker' });
  assert.match(result.content[0].text, /unique-project-marker\.txt \[filename match\]/);
});

test('directory listing is bounded to 100 entries', async t => {
  const { workspace } = await fixture(t);
  for (let index = 0; index < 105; index += 1) {
    await writeFile(path.join(workspace, 'entry-' + String(index).padStart(3, '0') + '.txt'), 'x');
  }
  const result = await handleWorkspaceTool('read', { path: '.' });
  assert.match(result.content[0].text, /6 more entries omitted/);
});

test('search finds a late match in a large workspace without serially timing out', { timeout: 30000 }, async t => {
  const { workspace } = await fixture(t);
  await Promise.all(Array.from({ length: 1200 }, (_, index) =>
    writeFile(
      path.join(workspace, 'entry-' + String(index).padStart(4, '0') + '.txt'),
      'ordinary workspace content ' + index + '\\n',
    ),
  ));
  await writeFile(path.join(workspace, 'zzzz-final-target.txt'), 'final-search-sentinel\\n');

  const started = Date.now();
  const result = await handleWorkspaceTool('search', { query: 'final-search-sentinel', limit: 5 });
  const elapsed = Date.now() - started;

  assert.equal(result.isError, undefined);
  assert.match(result.content[0].text, /zzzz-final-target\\.txt:1: final-search-sentinel/);
  assert.doesNotMatch(result.content[0].text, /30-second search budget/);
  assert.ok(elapsed < 25000, 'the 1,201-file search should finish inside the app tool timeout');
});

test('search returns cleanly when its parent request is cancelled', async t => {
  const { workspace } = await fixture(t);
  await Promise.all(Array.from({ length: 400 }, (_, index) =>
    writeFile(path.join(workspace, 'cancel-' + index + '.txt'), 'no matching content\\n'),
  ));
  const controller = new AbortController();
  const pending = handleWorkspaceTool(
    'search',
    { query: 'definitely-not-present', limit: 5 },
    { signal: controller.signal },
  );
  setTimeout(() => controller.abort(new Error('test cancellation')), 1);
  const result = await pending;
  assert.equal(result.isError, undefined);
  assert.match(result.content[0].text, /Searched/);
});
