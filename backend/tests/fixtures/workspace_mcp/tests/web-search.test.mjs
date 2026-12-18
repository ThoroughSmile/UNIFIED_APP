import test from 'node:test';
import assert from 'node:assert/strict';
import { handleWorkspaceTool } from '../workspace.mjs';

const sampleHtml = [
  '<div class="result results_links results_links_deep">',
  '<h2><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ffirst&amp;rut=abc">First &amp; useful result</a></h2>',
  '<a class="result__snippet">A useful search snippet for this page.</a>',
  '</div>',
  '<div class="result results_links results_links_deep">',
  '<h2><a class="result__a" href="https://second.example/page">Second result</a></h2>',
  '<a class="result__snippet">Another result summary.</a>',
  '</div>',
].join('\n');

test('web_search posts the query and returns ranked links and snippets', async t => {
  let requestedUrl = '';
  let requestedOptions = null;
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    requestedUrl = String(url);
    requestedOptions = options;
    return new Response(sampleHtml, { status: 200, headers: { 'content-type': 'text/html' } });
  });

  const result = await handleWorkspaceTool('web_search', { query: 'test query', count: 2 });

  assert.equal(result.isError, undefined);
  assert.equal(requestedUrl, 'https://html.duckduckgo.com/html/');
  assert.equal(requestedOptions.method, 'POST');
  assert.equal(new URLSearchParams(requestedOptions.body).get('q'), 'test query');
  assert.match(result.content[0].text, /First & useful result/);
  assert.match(result.content[0].text, /https:\/\/example\.com\/first/);
  assert.match(result.content[0].text, /A useful search snippet/);
  assert.match(result.content[0].text, /https:\/\/second\.example\/page/);
});

test('web_search turns object-shaped network failures into readable MCP errors', async t => {
  t.mock.method(globalThis, 'fetch', async () => {
    throw { code: 'ECONNRESET', message: { detail: 'transport failure' } };
  });

  const result = await handleWorkspaceTool('web_search', { query: 'test query' });

  assert.equal(result.isError, true);
  assert.equal(typeof result.content[0].text, 'string');
  assert.equal(result.content[0].text, 'Web search could not reach the search provider (ECONNRESET).');
  assert.doesNotMatch(result.content[0].text, /\[object Object\]/);
});

test('web_search reports network timeouts distinctly', async t => {
  t.mock.method(globalThis, 'fetch', async () => {
    const error = new Error('timeout');
    error.name = 'TimeoutError';
    throw error;
  });

  const result = await handleWorkspaceTool('web_search', { query: 'test query' });

  assert.equal(result.isError, true);
  assert.equal(result.content[0].text, 'Web search timed out while contacting the search provider.');
});
