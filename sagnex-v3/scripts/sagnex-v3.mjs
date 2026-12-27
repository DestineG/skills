import { randomUUID } from 'node:crypto';
import { mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';

export class ClientError extends Error {
  constructor(errorCode, details = {}) {
    super(errorCode);
    this.errorCode = errorCode;
    Object.assign(this, details);
  }
}

export function check(condition, code = 'INVALID_INPUT', details) {
  if (!condition) throw new ClientError(code, details);
}

export const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

// Keep credentials out of JSON, including echoed server data, keys and diagnostics.
function redact(value, token) {
  if (typeof value === 'string') {
    const text = token ? value.replaceAll(token, '[REDACTED]') : value;
    return text.replace(/\bBearer\s+[^\s"']+/gi, 'Bearer [REDACTED]');
  }
  if (Array.isArray(value)) return value.map(item => redact(item, token));
  if (!isObject(value)) return value;
  return Object.fromEntries(Object.entries(value).map(([key, v]) =>
    [redact(key, token), redact(v, token)]));
}

export function failure(error) {
  if (error instanceof ClientError) return { ok: false, ...error };
  // Never forward native messages. They may include input fragments, paths or headers.
  return { ok: false, errorCode: 'LOCAL_IO_ERROR' };
}

export function parseJSON(text, code = 'INVALID_JSON') {
  try { return JSON.parse(text.replace(/^\uFEFF/, '')); }
  catch { throw new ClientError(code); }
}

export function readJSON(path, missing) {
  try { return parseJSON(readFileSync(path, 'utf8')); }
  catch (error) {
    if (error.code === 'ENOENT' && arguments.length > 1) return missing;
    throw new ClientError(error.errorCode ?? 'FILE_READ_FAILED');
  }
}

export function writePrivate(path, value) {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 });
  writeFileSync(path, JSON.stringify(value) + '\n', { flag: 'wx', mode: 0o600, flush: true });
}

export function atomicJSON(path, value) {
  const tmp = path + '.' + randomUUID() + '.tmp';
  try {
    writePrivate(tmp, value);
    renameSync(tmp, path);
  } finally {
    try { unlinkSync(tmp); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
}

const commonFlags = ['url', 'token', 'token-file', 'config', 'timeout-ms'];
export function parseArgs(argv, options = [], switches = []) {
  const flags = Object.create(null);
  const args = [];
  const allowed = new Set([...commonFlags, ...options]);
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--') { args.push(...argv.slice(i + 1)); break; }
    if (!arg.startsWith('--')) { args.push(arg); continue; }
    const [name, value] = arg.slice(2).split(/=(.*)/s);
    check(!Object.hasOwn(flags, name), 'DUPLICATE_FLAG');
    if (switches.includes(name)) {
      check(value === undefined, 'INVALID_FLAG');
      flags[name] = true;
    } else {
      check(allowed.has(name), 'UNKNOWN_FLAG');
      check(value !== undefined || !argv[i + 1]?.startsWith('--'), 'FLAG_VALUE_REQUIRED');
      flags[name] = value ?? argv[++i];
      check(flags[name]?.length, 'FLAG_VALUE_REQUIRED');
    }
  }
  return { flags, args };
}

function baseURL(raw) {
  check(typeof raw === 'string' && /^https?:\/\//i.test(raw), 'INVALID_URL');
  let url;
  try { url = new URL(raw); } catch { throw new ClientError('INVALID_URL'); }
  check(!url.username && !url.password && !/^https?:\/\/[^/?#]*@/i.test(raw), 'URL_CREDENTIALS_FORBIDDEN');
  check(!url.search && !url.hash, 'INVALID_URL');
  return url.href.replace(/\/+$/, '').replace(/\/mcp$/, '');
}

export function loadConfig(flags = {}, env = process.env, home = homedir()) {
  const fromEnv = name => env[name] === '' ? undefined : env[name];
  const explicit = flags.config ?? fromEnv('SAGNEX_V3_CONFIG');
  const configPath = resolve(explicit ?? join(home, '.config', 'sagnex-v3', 'config.json'));
  const file = explicit ? readJSON(configPath) : readJSON(configPath, {});
  check(isObject(file), 'INVALID_CONFIG');
  const url = baseURL(flags.url ?? fromEnv('SAGNEX_V3_URL') ?? file.url ?? 'http://127.0.0.1:4317');
  const source = {
    config: flags.config ? 'cli' : env.SAGNEX_V3_CONFIG ? 'env' : 'default',
    url: flags.url ? 'cli' : env.SAGNEX_V3_URL ? 'env' : file.url ? 'config' : 'default',
    token: 'none',
  };
  let token = '';
  // Choose the credential layer first. An explicit file must never fall through to another token.
  for (const [layer, direct, path] of [
    ['cli', flags.token, flags['token-file']],
    ['env', fromEnv('SAGNEX_V3_TOKEN'), fromEnv('SAGNEX_V3_TOKEN_FILE')],
    ['config', file.token, file.tokenFile],
  ]) {
    if (direct == null && path == null) continue;
    if (direct != null) {
      check(typeof direct === 'string', 'INVALID_TOKEN');
      token = direct.trim();
      source.token = layer;
    } else {
      check(typeof path === 'string' && path.trim(), 'INVALID_TOKEN_FILE');
      const filePath = layer === 'config' ? resolve(dirname(configPath), path) : path;
      try { token = readFileSync(filePath, 'utf8').trim(); }
      catch { throw new ClientError('TOKEN_FILE_UNREADABLE'); }
      source.token = layer + ':file';
    }
    check(/^[\x21-\x7e]+$/.test(token), 'INVALID_TOKEN');
    break;
  }
  const timeoutMs = Number(flags['timeout-ms'] ?? file.timeoutMs ?? 15000);
  check(Number.isSafeInteger(timeoutMs) && timeoutMs > 0 && timeoutMs <= 2147483647, 'INVALID_TIMEOUT');
  return Object.defineProperty({ url, source, timeoutMs }, 'token', { value: token });
}

function remoteError(config, data, status, fallback) {
  const safe = redact(data, config.token);
  const code = /^[A-Z][A-Z0-9_]*$/.test(safe?.errorCode) ? safe.errorCode : fallback;
  const httpStatus = Number.isInteger(safe?.httpStatus) ? safe.httpStatus : status;
  const details = { httpStatus, retryable: safe?.retryable ?? (httpStatus >= 500) };
  for (const key of ['nextAction', 'reason', 'diff', 'conflicts', 'baselineUnavailable', 'requiredMode',
    'requiresCascadeAcknowledgement', 'unfinishedPredecessors', 'arguments', 'componentCount']) {
    if (safe?.[key] !== undefined) details[key] = safe[key];
  }
  if (code === 'CONFLICT_REV') details.conflicts ??= details.diff ?? [];
  return new ClientError(code, details);
}

async function request(config, path, options = {}) {
  const signal = AbortSignal.timeout(config.timeoutMs ?? 15000);
  try {
    const response = await fetch(config.url + path, { ...options, signal, redirect: 'error' });
    if (!response.ok && response.status !== 304) {
      const body = await response.text();
      let data;
      try { data = JSON.parse(body); } catch { /* A proxy may send HTML. */ }
      throw remoteError(config, data?.error?.data ?? data, response.status, 'HTTP_ERROR');
    }
    return response;
  } catch (error) {
    if (error instanceof ClientError) throw error;
    throw networkError(signal.aborted);
  }
}

function networkError(timeout) {
  return new ClientError(timeout ? 'TIMEOUT' : 'UNREACHABLE', { retryable: true });
}

async function jsonBody(response) {
  let text;
  try { text = await response.text(); }
  catch (error) { throw networkError(['TimeoutError', 'AbortError'].includes(error.name)); }
  return parseJSON(text, 'INVALID_RESPONSE');
}

// Stop at our response even when a proxy keeps the event stream open.
export async function readSSE(response, id) {
  let buffer = '';
  const decoder = new TextDecoder();
  function message(event) {
    const data = event.split(/\r\n|\r|\n/).filter(line => line.startsWith('data:'))
      .map(line => line.slice(5).replace(/^ /, '')).join('\n');
    if (!data.trim()) return;
    const packet = parseJSON(data, 'INVALID_MCP_RESPONSE');
    if (packet?.id === id) return packet;
  }
  try {
    for await (const bytes of response.body) {
      buffer += decoder.decode(bytes, { stream: true });
      let boundary;
      while ((boundary = /\r\n\r\n|\n\n|\r\r/.exec(buffer))) {
        const found = message(buffer.slice(0, boundary.index));
        if (found) return found;
        buffer = buffer.slice(boundary.index + boundary[0].length);
      }
    }
    const last = message(buffer + decoder.decode());
    if (last) return last;
  } catch (error) {
    if (error instanceof ClientError) throw error;
    throw networkError(['TimeoutError', 'AbortError'].includes(error.name));
  }
  throw new ClientError('INVALID_MCP_RESPONSE');
}

const protocolVersion = '2025-11-25';
export async function rpc(config, method, params = {}) {
  check(config.token, 'MCP_TOKEN_REQUIRED');
  const id = method.startsWith('notifications/') ? undefined : randomUUID();
  const response = await request(config, '/mcp', {
    method: 'POST',
    headers: {
      Authorization: 'Bearer ' + config.token,
      Accept: 'application/json, text/event-stream',
      'Content-Type': 'application/json',
      'MCP-Protocol-Version': protocolVersion,
    },
    body: JSON.stringify({ jsonrpc: '2.0', id, method, params }),
  });
  if (id === undefined) { await response.body?.cancel(); return; }
  const eventStream = /^text\/event-stream\b/i.test(response.headers.get('content-type'));
  const packet = eventStream ? await readSSE(response, id) : await jsonBody(response);
  if (packet?.error) {
    throw remoteError(config, packet.error.data, response.status, 'MCP_RPC_ERROR');
  }
  check(packet?.id === id && isObject(packet.result), 'INVALID_MCP_RESPONSE');
  return packet.result;
}

export async function callTool(config, name, args = {}) {
  check(typeof name === 'string' && name && isObject(args));
  const result = await rpc(config, 'tools/call', { name, arguments: args });
  let data = result.structuredContent;
  if (data == null) {
    const text = result.content?.find(item => item.type === 'text')?.text;
    if (result.isError) {
      try { data = JSON.parse(text); } catch { /* Avoid reflecting SDK validation input. */ }
    } else {
      data = parseJSON(text, 'INVALID_MCP_RESPONSE');
    }
  }
  if (result.isError) throw remoteError(config, data, 400, 'MCP_TOOL_ERROR');
  return data;
}

export async function listTools(config, schemas = false) {
  const { tools } = await rpc(config, 'tools/list');
  check(Array.isArray(tools), 'INVALID_MCP_RESPONSE');
  return tools.map(({ name, description, inputSchema }) =>
    schemas ? { name, description, inputSchema } : { name, description });
}

export async function getFocus(config, { includePaused, includeNotes, timezone, cacheFile } = {}) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries({ includePaused, includeNotes })) {
    if (value === undefined) continue;
    check(['true', 'false', '1', '0'].includes(String(value)), 'INVALID_BOOLEAN');
    query.set(key, String(value));
  }
  if (timezone !== undefined) query.set('timezone', timezone);
  const path = '/api/views/focus' + (query.size ? '?' + query : '');
  const url = config.url + path;
  const cache = cacheFile && readJSON(cacheFile, null);
  const match = cache?.url === url && cache.etag && isObject(cache.view);
  const response = await request(config, path, {
    headers: match ? { 'If-None-Match': cache.etag } : {},
  });
  if (response.status === 304) {
    check(match, 'CACHE_MISS');
    return { notModified: true, etag: cache.etag, view: cache.view };
  }
  const view = await jsonBody(response);
  check(Array.isArray(view?.inProgressCards) && Array.isArray(view.pausedCards) &&
    Array.isArray(view.upcomingDue) && view.meta, 'INVALID_FOCUS_RESPONSE');
  const etag = response.headers.get('etag');
  if (cacheFile) atomicJSON(cacheFile, redact({ url, etag, view }, config.token));
  return { notModified: false, etag, view };
}

export async function doctor(config) {
  const probe = async fn => {
    try { return await fn(); } catch (error) { return failure(error); }
  };
  const [health, focus, mcp] = await Promise.all([
    probe(async () => {
      const data = await jsonBody(await request(config, '/api/health'));
      return { ok: data?.ok === true, status: data?.status };
    }),
    probe(async () => {
      const { view, etag } = await getFocus(config);
      return { ok: true, etag, readVersion: view.meta.readVersion };
    }),
    probe(async () => {
      const init = await rpc(config, 'initialize', {
        protocolVersion, capabilities: {}, clientInfo: { name: 'sagnex-v3', version: '1.0' },
      });
      await rpc(config, 'notifications/initialized');
      const tools = await listTools(config);
      const { mode } = await callTool(config, 'workspace_summary');
      return { ok: true, mode, toolCount: tools.length, serverName: init.serverInfo.name };
    }),
  ]);
  return redact({ ok: health.ok && focus.ok && mcp.ok, health, focus, mcp,
    config: { source: config.source, timeoutMs: config.timeoutMs } }, config.token);
}

export async function inputJSON(flags = {}) {
  check(!(flags.args && flags['input-file']), 'AMBIGUOUS_INPUT');
  if (flags.args) return parseJSON(flags.args);
  if (flags['input-file']) return readJSON(flags['input-file']);
  if (process.stdin.isTTY) return {};
  process.stdin.setEncoding('utf8');
  let body = '';
  for await (const chunk of process.stdin) body += chunk;
  return body.trim() ? parseJSON(body) : {};
}

export async function runCLI(main, options, switches) {
  let config;
  let output;
  try {
    const { args, flags } = parseArgs(process.argv.slice(2), options, switches);
    config = loadConfig(flags);
    output = await main(config, args, flags);
  } catch (error) {
    output = failure(error);
  }
  if (output?.ok === false) process.exitCode = 1;
  process.stdout.write(JSON.stringify(redact(output, config?.token)) + '\n');
}

export async function clientCommand(config, args, flags = {}) {
  const [cmd, arg] = args;
  check(args.length === (['card', 'call', 'search'].includes(cmd) ? 2 : 1), 'INVALID_ARGUMENTS');
  check(!flags.schemas || cmd === 'tools', 'INVALID_FLAG');
  switch (cmd) {
    case 'doctor': return doctor(config);
    case 'tools': return listTools(config, flags.schemas);
    case 'focus': return getFocus(config, {
      includePaused: flags['include-paused'], includeNotes: flags['include-notes'],
      timezone: flags.timezone, cacheFile: flags['cache-file'],
    });
    case 'summary': return callTool(config, 'workspace_summary');
    case 'card': return callTool(config, 'get_card', { cardId: arg });
    case 'search': return callTool(config, 'search_workspace', { keyword: arg });
    case 'call': {
      const input = await inputJSON(flags);
      check(isObject(input));
      if (flags['auto-request-id'] && !Object.hasOwn(input, 'clientRequestId')) {
        input.clientRequestId = randomUUID();
      }
      return callTool(config, arg, input);
    }
    default: throw new ClientError('UNKNOWN_COMMAND');
  }
}

if (import.meta.main) {
  await runCLI(clientCommand, ['include-paused', 'include-notes', 'timezone', 'cache-file', 'args', 'input-file'],
    ['auto-request-id', 'schemas']);
}
