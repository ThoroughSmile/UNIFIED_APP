import { createReadStream } from 'node:fs';
import { open, stat } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import path from 'node:path';

export function isWithin(root, target) {
  const relative = path.relative(root, target);
  return relative === '' || (!relative.startsWith(`..${path.sep}`) && relative !== '..' && !path.isAbsolute(relative));
}

export function hasPathSeparator(value) {
  return /[\\/]/.test(String(value ?? ''));
}

// These defaults match the Windows settings panel and the public example config.
export const DEFAULT_MAX_READ_LINES = 100;
export const DEFAULT_MAX_READ_CHARS = 8_000;
const MAX_READ_LINES_LIMIT = 2_000;
const MAX_READ_CHARS_LIMIT = 120_000;
const MAX_CACHED_INDEXES = 128;
const MAX_INDEXED_FILE_BYTES = 32 * 1024 * 1024;
const MAX_INDEXED_LINES = 2_000_000;
const MAX_CACHED_LINE_ENTRIES = 5_000_000;
const INDEX_CHUNK_BYTES = 256 * 1024;

function throwIfAborted(signal) {
  if (!signal?.aborted) return;
  if (signal.reason instanceof Error) throw signal.reason;
  const error = new Error(typeof signal.reason === 'string' && signal.reason.trim()
    ? signal.reason.trim() : 'The file read was cancelled.');
  error.name = 'AbortError';
  throw error;
}

const lineIndexCache = new Map();
let cachedLineEntries = 0;

function removeCachedIndex(filePath) {
  const cached = lineIndexCache.get(filePath);
  if (cached) cachedLineEntries -= cached.index.offsets.length;
  lineIndexCache.delete(filePath);
}

export function normalizeWorkspaceSettings(raw, fallbackRoot = process.env.WORKSPACE_ROOT || process.cwd()) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new Error('Workspace settings must be a JSON object.');
  const accessMode = raw.accessMode ?? 'restricted';
  const permissionMode = raw.permissionMode ?? 'safe';
  if (!['restricted', 'unrestricted'].includes(accessMode)) throw new Error("accessMode must be 'restricted' or 'unrestricted'.");
  if (!['safe', 'operator'].includes(permissionMode)) throw new Error("permissionMode must be 'safe' or 'operator'.");
  const workspaceRoot = String(raw.workspaceRoot ?? fallbackRoot).trim();
  if (!workspaceRoot) throw new Error('A workspace folder is required for relative paths.');
  const allowedRoot = accessMode === 'restricted' ? String(raw.allowedRoot ?? workspaceRoot).trim() : null;
  if (accessMode === 'restricted' && !allowedRoot) throw new Error('Restricted mode requires an allowed folder.');
  const maxReadLines = Number(raw.maxReadLines ?? DEFAULT_MAX_READ_LINES);
  const maxReadChars = Number(raw.maxReadChars ?? DEFAULT_MAX_READ_CHARS);
  if (!Number.isInteger(maxReadLines) || maxReadLines < 100 || maxReadLines > MAX_READ_LINES_LIMIT) {
    throw new Error(`Maximum lines per read must be between 100 and ${MAX_READ_LINES_LIMIT}.`);
  }
  if (!Number.isInteger(maxReadChars) || maxReadChars < 4_000 || maxReadChars > MAX_READ_CHARS_LIMIT) {
    throw new Error(`Maximum characters per read must be between 4,000 and ${MAX_READ_CHARS_LIMIT}.`);
  }
  return { schemaVersion: 2, accessMode, allowedRoot, workspaceRoot, permissionMode, maxReadLines, maxReadChars };
}

function signature(info) {
  return `${info.dev}:${info.ino}:${info.size}:${info.mtimeMs}:${info.ctimeMs}`;
}

function cacheLineIndex(filePath, key, index) {
  removeCachedIndex(filePath);
  if (index.offsets.length > MAX_CACHED_LINE_ENTRIES) return;
  while (lineIndexCache.size >= MAX_CACHED_INDEXES || cachedLineEntries + index.offsets.length > MAX_CACHED_LINE_ENTRIES) {
    const oldest = lineIndexCache.keys().next().value;
    if (oldest === undefined) break;
    removeCachedIndex(oldest);
  }
  lineIndexCache.set(filePath, { key, index, usedAt: Date.now() });
  cachedLineEntries += index.offsets.length;
}

async function buildLineIndex(filePath, expectedInfo, signal) {
  const handle = await open(filePath, 'r');
  try {
    const offsets = [0];
    const buffer = Buffer.allocUnsafe(INDEX_CHUNK_BYTES);
    let position = 0;
    let lastByte = -1;
    while (position < expectedInfo.size) {
      throwIfAborted(signal);
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, position);
      if (!bytesRead) break;
      for (let i = 0; i < bytesRead; i += 1) {
        if (buffer[i] === 0x0a) {
          offsets.push(position + i + 1);
          if (offsets.length > MAX_INDEXED_LINES) return null;
        }
      }
      lastByte = buffer[bytesRead - 1];
      position += bytesRead;
    }
    throwIfAborted(signal);
    const after = await handle.stat();
    if (signature(after) !== signature(expectedInfo)) return null;
    if (expectedInfo.size === 0) offsets.length = 0;
    else if (lastByte === 0x0a && offsets.at(-1) === expectedInfo.size) offsets.pop();
    return { offsets, lineCount: offsets.length, fileSize: expectedInfo.size, key: signature(expectedInfo) };
  } finally {
    await handle.close();
  }
}

async function getLineIndex(filePath, info, signal) {
  throwIfAborted(signal);
  const key = signature(info);
  const cached = lineIndexCache.get(filePath);
  if (cached?.key === key) {
    cached.usedAt = Date.now();
    lineIndexCache.delete(filePath);
    lineIndexCache.set(filePath, cached);
    return cached.index;
  }
  removeCachedIndex(filePath);
  // Avoid a full-file scan when the caller only needs a small range from a
  // large file. Stream the requested range instead; the default read limit is
  // only 100 lines / 8,000 characters.
  if (info.size > MAX_INDEXED_FILE_BYTES) return null;
  const index = await buildLineIndex(filePath, info, signal);
  if (index) cacheLineIndex(filePath, key, index);
  return index;
}

function formatCompleteLines(raw, firstLine, maxReadChars, byteTruncated) {
  const rawLines = raw.split('\n');
  const endsWithNewline = raw.endsWith('\n');
  let partialLineDropped = false;

  if (endsWithNewline) {
    rawLines.pop();
  } else if (byteTruncated) {
    rawLines.pop();
    partialLineDropped = true;
  }

  const selected = [];
  let usedChars = 0;
  let nextLine = null;
  let lineTooLong = false;
  let blockedLine = null;
  let characterLimitReached = false;

  for (let offset = 0; offset < rawLines.length; offset += 1) {
    const content = rawLines[offset].endsWith('\r') ? rawLines[offset].slice(0, -1) : rawLines[offset];
    const lineNumber = firstLine + offset;
    const formatted = `${lineNumber}: ${content}`;
    const addedChars = formatted.length + (selected.length ? 1 : 0);
    if (usedChars + addedChars > maxReadChars) {
      nextLine = lineNumber;
      blockedLine = lineNumber;
      lineTooLong = formatted.length > maxReadChars;
      characterLimitReached = true;
      break;
    }
    selected.push(formatted);
    usedChars += addedChars;
  }

  if (!characterLimitReached && partialLineDropped) {
    nextLine = firstLine + selected.length;
    blockedLine = nextLine;
    lineTooLong = selected.length === 0;
  }

  return {
    selected,
    nextLine: nextLine ?? (selected.length ? firstLine + selected.length : null),
    truncated: characterLimitReached || partialLineDropped,
    lineTooLong,
    blockedLine,
    characterLimitReached,
    partialLineDropped,
  };
}

async function readLineRangeSequential(filePath, firstLine, lastLine, maxReadChars, signal) {
  throwIfAborted(signal);
  const input = createReadStream(filePath, {
    encoding: 'utf8',
    ...(signal ? { signal } : {}),
  });
  const lines = createInterface({ input, crlfDelay: Infinity });
  const selected = [];
  let lineNumber = 0;
  let totalLines = 0;
  let usedChars = 0;
  let nextLine = null;
  let lineTooLong = false;
  let blockedLine = null;
  let truncated = false;
  try {
    for await (const line of lines) {
      throwIfAborted(signal);
      lineNumber += 1;
      totalLines = lineNumber;
      if (lineNumber < firstLine) continue;
      if (lineNumber > lastLine) {
        totalLines = null;
        lines.close();
        input.destroy();
        break;
      }
      const formatted = `${lineNumber}: ${line}`;
      const addedChars = formatted.length + (selected.length ? 1 : 0);
      if (usedChars + addedChars > maxReadChars) {
        nextLine = lineNumber;
        blockedLine = lineNumber;
        lineTooLong = formatted.length > maxReadChars;
        truncated = true;
        totalLines = null;
        lines.close();
        input.destroy();
        break;
      }
      selected.push(formatted);
      usedChars += addedChars;
    }
  } finally {
    lines.close();
    input.destroy();
  }
  throwIfAborted(signal);
  const lineCountKnown = totalLines !== null;
  if (nextLine === null && selected.length) nextLine = firstLine + selected.length;
  return {
    selected,
    totalLines,
    lineCountKnown,
    startLine: firstLine,
    endLine: selected.length ? firstLine + selected.length - 1 : firstLine - 1,
    nextLine,
    moreLines: lineCountKnown ? nextLine !== null && nextLine <= totalLines : true,
    indexed: false,
    truncated,
    lineTooLong,
    blockedLine,
  };
}

export async function readFileRange(filePath, firstLine, requestedEndLine, limits = {}) {
  const maxReadLines = limits.maxReadLines ?? DEFAULT_MAX_READ_LINES;
  const maxReadChars = limits.maxReadChars ?? DEFAULT_MAX_READ_CHARS;
  const signal = limits.signal;
  throwIfAborted(signal);
  if (!Number.isInteger(firstLine) || firstLine < 1) throw new Error('start_line must be a positive whole number.');
  if (!Number.isInteger(requestedEndLine) || requestedEndLine < firstLine) throw new Error('end_line must be greater than or equal to start_line.');
  const cappedEnd = Math.min(requestedEndLine, firstLine + maxReadLines - 1);
  const info = await stat(filePath);
  throwIfAborted(signal);
  const index = await getLineIndex(filePath, info, signal);
  throwIfAborted(signal);

  if (!index) {
    const sequential = await readLineRangeSequential(filePath, firstLine, cappedEnd, maxReadChars, signal);
    return {
      ...sequential,
      requestedEndLine,
      capped: cappedEnd < requestedEndLine,
      maxReadChars,
      indexFallback: true,
    };
  }

  if (firstLine > index.lineCount) {
    return {
      selected: [], totalLines: index.lineCount, lineCountKnown: true,
      startLine: firstLine, endLine: index.lineCount, nextLine: null,
      moreLines: false, capped: cappedEnd < requestedEndLine, truncated: false,
      lineTooLong: false, blockedLine: null, indexed: true,
    };
  }

  const actualEnd = Math.min(cappedEnd, index.lineCount);
  const startByte = index.offsets[firstLine - 1];
  const endByte = actualEnd < index.lineCount ? index.offsets[actualEnd] : index.fileSize;
  const byteLength = Math.max(0, endByte - startByte);
  // UTF-8 can use up to four bytes per Unicode code point. Extra room accounts
  // for the line-number prefixes while keeping the read bounded.
  const maxBytes = Math.min(byteLength, maxReadChars * 4 + maxReadLines * 16 + 4);
  throwIfAborted(signal);
  const handle = await open(filePath, 'r');
  let raw;
  try {
    const current = await handle.stat();
    if (signature(current) !== index.key) {
      removeCachedIndex(filePath);
      throw new Error('This file changed while it was being read. Please retry the read.');
    }
    const buffer = Buffer.allocUnsafe(maxBytes);
    const { bytesRead } = await handle.read(buffer, 0, maxBytes, startByte);
    raw = buffer.subarray(0, bytesRead).toString('utf8');
    throwIfAborted(signal);
    const after = await handle.stat();
    if (signature(after) !== index.key) {
      removeCachedIndex(filePath);
      throw new Error('This file changed while it was being read. Please retry the read.');
    }
  } finally {
    await handle.close();
  }

  throwIfAborted(signal);
  const byteTruncated = maxBytes < byteLength;
  const formatted = formatCompleteLines(raw, firstLine, maxReadChars, byteTruncated);
  const endLine = formatted.selected.length ? firstLine + formatted.selected.length - 1 : firstLine - 1;
  const nextLine = formatted.nextLine;
  return {
    selected: formatted.selected,
    totalLines: index.lineCount,
    lineCountKnown: true,
    startLine: firstLine,
    endLine,
    nextLine: nextLine !== null && nextLine <= index.lineCount ? nextLine : null,
    requestedEndLine,
    moreLines: nextLine !== null && nextLine <= index.lineCount,
    capped: cappedEnd < requestedEndLine,
    truncated: formatted.truncated,
    lineTooLong: formatted.lineTooLong,
    blockedLine: formatted.blockedLine,
    indexed: true,
  };
}

export function invalidateLineIndex(filePath) {
  removeCachedIndex(filePath);
}

export function getLineIndexCacheSize() {
  return lineIndexCache.size;
}

export function createRepeatGuard(windowMs = 120_000, maxEntries = 512) {
  const requests = new Map();
  return (key, now = Date.now()) => {
    const previous = requests.get(key);
    const count = previous && now - previous.lastAt <= windowMs ? previous.count + 1 : 1;
    requests.delete(key);
    requests.set(key, { count, lastAt: now });
    while (requests.size > maxEntries) {
      const oldest = requests.keys().next().value;
      if (oldest === undefined) break;
      requests.delete(oldest);
    }
    return count;
  };
}
