import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import {
  existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, unlinkSync, writeFileSync,
} from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { startSagnexServer } from 'file:///d:/Projects/tools/SagnexV3/packages/server/dist/app.js';
import { loadMcpConfig } from 'file:///d:/Projects/tools/SagnexV3/packages/server/dist/mcp/auth.js';
import {
  callTool, doctor, getFocus, loadConfig, parseArgs, readJSON, rpc,
} from './sagnex-v3.mjs';
import {
  bridgeOptions, buildPlan, cleanPaper, commitPush, isSensitive, readLedger, runSlip, validatePlan, withLedger,
} from './slip-bridge.mjs';

const root = resolve(import.meta.dirname, '..');
const slipCLI = 'D:\\Projects\\tools\\Slip\\target\\release\\slip.exe';
const secret = 'sk-secret-1234567890abcdef';
const markers = /[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|#\d+|!(?:done|local|sync)/i;
const raw = path => readFileSync(path, 'utf8');
const put = (path, data) => writeFileSync(path, JSON.stringify(data));
const change = (doc, payload) => ({ noteId: doc.id, expectedRev: doc.rev, expectedToken: doc.casToken, ...payload });
const tick = id => ({ op: 'set_checked', block_id: id, checked: true });
const insert = (after, id, text, indent = 1) => ({
  op: 'insert_block', after_block_id: after, block: { type: 'text', id, text, indent },
});
const edit = (id, text, indent = 1) => ({ op: 'replace_block', block_id: id, block: { type: 'text', text, indent } });
const proposal = ({ expectedRev, expectedToken, plan }) => ({ expectedRev, expectedToken, ...plan });
const actions = items => [...items.checkedMapped, ...items.indentedNotesMapped];
const failCode = errorCode => ({ errorCode });

function temp(t, close) {
  const dir = mkdtempSync(join(root, '.sagnex-test-'));
  t.after(async () => {
    await close?.();
    assert.equal(dirname(resolve(dir)), root);
    assert.ok(basename(dir).startsWith('.sagnex-test-'));
    rmSync(dir, { recursive: true, force: true, maxRetries: 6, retryDelay: 100 });
    assert.ok(!existsSync(dir));
  });
  return dir;
}

// Use asynchronous child processes so the in-process loopback server can respond.
// Neither credentials nor unfiltered child output are included in assertion messages.
async function cli(dir, env, script, args, input, exit, secrets) {
  const child = spawn(process.execPath, [join(import.meta.dirname, script), ...args], {
    cwd: dir, env, shell: false, windowsHide: true, timeout: 25000,
  });
  let stdout = '', stderr = '';
  child.stdout.setEncoding('utf8').on('data', data => { stdout += data; });
  child.stderr.setEncoding('utf8').on('data', data => { stderr += data; });
  const closed = new Promise((done, reject) => {
    child.once('error', reject);
    child.once('close', done);
  });
  child.stdin.end(input === undefined ? '' : typeof input === 'string' ? input : JSON.stringify(input));
  const code = await closed;
  for (const value of secrets) {
    assert.ok(!stdout.includes(value) && !stderr.includes(value), 'sensitive data in child output');
  }
  assert.ok(!stderr, 'unexpected stderr');
  let output;
  try { output = JSON.parse(stdout); } catch { assert.fail('CLI must emit exactly one JSON value'); }
  assert.equal(code, exit, script + ' ' + args[0] + ' ' + (output.errorCode ?? 'unexpected exit'));
  return output;
}

async function fixture(t, mode = 'full') {
  let app, closing;
  const stop = () => closing ??= app?.close();
  const dir = temp(t, stop);
  const tokenFile = join(dir, 'mcp.token');
  const token = randomUUID() + randomUUID();
  writeFileSync(tokenFile, token + '\r\n', { mode: 0o600 });
  const dataDir = join(dir, 'server');
  let time = Date.parse('2026-12-27T08:00:00Z');
  const now = () => new Date(time).toISOString();
  const mcp = loadMcpConfig({ SAGNEX_MCP_TOKEN_FILE: tokenFile, SAGNEX_MCP_MODE: mode });
  assert.ok(mcp);
  app = await startSagnexServer({ mcp, host: '127.0.0.1', port: 0, dataDir, now });
  assert.match(app.baseUrl, /^http:\/\/127\.0\.0\.1:\d+$/);
  assert.equal(app.dbPath, join(dataDir, 'workspace.sqlite'));
  const options = { slipCLI, ledgerPath: join(dir, 'private', 'ledger.json'), dataDir: join(dir, 'Slip isolated') };
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) =>
    !/^(?:SAGNEX_|SLIP_|NODE_OPTIONS|NODE_TEST_CONTEXT|NODE_V8_COVERAGE|NODE_COMPILE_CACHE)/i.test(key)));
  Object.assign(env, {
    APPDATA: dir, LOCALAPPDATA: dir, HOME: dir, USERPROFILE: dir, TEMP: dir, TMP: dir,
    SAGNEX_V3_URL: app.baseUrl, SAGNEX_V3_TOKEN_FILE: tokenFile, SAGNEX_V3_SLIP_LEDGER: options.ledgerPath,
    SAGNEX_SLIP_CLI_PATH: slipCLI, SAGNEX_SLIP_DATA_DIR: options.dataDir, SLIP_DATA_DIR: options.dataDir,
  });
  const config = loadConfig({}, env, dir);
  const forbidden = [token, secret];
  const client = (args, input, exit = 0) => cli(dir, env, 'sagnex-v3.mjs', args, input, exit, forbidden);
  const bridge = (args, input, exit = 0) => cli(dir, env, 'slip-bridge.mjs', [
    ...args, '--ledger-path', options.ledgerPath, '--slip-cli', slipCLI, '--slip-data-dir', options.dataDir,
  ], input, exit, forbidden);
  const tool = (name, args) => callTool(config, name, args);
  const write = (name, args) => tool(name, { clientRequestId: randomUUID(), ...args });
  const card = cardId => tool('get_card', { cardId });
  const slip = (args, payload) => runSlip(options, args, payload);
  const today = () => slip(['read', 'today']);
  const ledger = () => readLedger(options.ledgerPath);
  const patch = (doc, operations) => slip(['patch'], change(doc, { operations }));
  const collect = () => bridge(['push', 'collect']);
  const pull = () => bridge(['pull', 'apply', '--from-focus']);
  return { dir, env, tokenFile, app, config, client, bridge, tool, write, card, slip, today, ledger,
    patch, collect, pull, options, forbidden, stop, now, advance: ms => { time += ms; } };
}

async function project(f, { title = 'Release', task = 'Review', context, status = 'in_progress', dueAt } = {}) {
  const { cardId, taskIds } = await f.write('create_card', {
    title, initialStream: { tasks: [{ key: 'a', title: task, dueAt }] },
  });
  const taskId = taskIds.a;
  if (status !== 'todo') {
    await f.write('task_status', { action: 'set', taskId, toStatus: status,
      readToken: (await f.card(cardId)).meta.readToken });
  }
  if (context) {
    await f.write('manage_note', { action: 'create', targetType: 'task', targetId: taskId, content: context,
      readToken: (await f.card(cardId)).meta.readToken });
  }
  return { cardId, taskId };
}

async function morning(t) {
  const f = await fixture(t);
  const target = await project(f, { context: '已完成初稿' });
  await f.pull();
  const doc = f.today();
  const id = doc.blocks.find(b => b.type === 'check').id;
  return { ...f, ...target, doc, id, ctx: id + '_ctx' };
}

test('config selects flags, environment, then file per setting, even across token and token-file', t => {
  const dir = temp(t);
  const defaultDir = join(dir, '.config', 'sagnex-v3');
  mkdirSync(defaultDir, { recursive: true });
  const a = randomUUID(), b = randomUUID(), c = randomUUID();
  const tokenFile = join(defaultDir, 'mcp.token');
  writeFileSync(tokenFile, a + '\n');
  put(join(defaultDir, 'config.json'), { url: 'http://127.0.0.1:1111/', tokenFile: 'mcp.token' });
  const fallback = loadConfig({}, {}, dir);
  assert.equal(fallback.url, 'http://127.0.0.1:1111');
  assert.equal(fallback.timeoutMs, 15000);
  assert.ok(fallback.token === a && !JSON.stringify(fallback).includes(a));
  const alternate = join(dir, 'other.json');
  put(alternate, { url: 'http://127.0.0.1:2222', token: b });
  assert.ok(loadConfig({}, { SAGNEX_V3_CONFIG: alternate }, dir).token === b);
  const env = { SAGNEX_V3_TOKEN: c, SAGNEX_V3_URL: 'http://127.0.0.1:3333', SAGNEX_V3_CONFIG: alternate };
  const preferred = loadConfig({}, env, dir);
  assert.equal(preferred.url, env.SAGNEX_V3_URL);
  assert.ok(preferred.token === c);
  const flags = parseArgs(['--url=https://localhost:4444/mcp', '--token-file', tokenFile, '--config', alternate]).flags;
  const config = loadConfig(flags, { ...env, SAGNEX_V3_CONFIG: 'missing' }, dir);
  assert.equal(config.url, 'https://localhost:4444');
  assert.equal(config.source.token, 'cli:file');
  assert.ok(config.token === a);
  assert.ok(loadConfig({ token: c }, { SAGNEX_V3_TOKEN_FILE: tokenFile }, dir).token === c);
  assert.ok(loadConfig({}, { SAGNEX_V3_TOKEN_FILE: tokenFile, SAGNEX_V3_CONFIG: alternate }, dir).token === a);
  assert.throws(() => loadConfig({ 'token-file': join(dir, 'missing') }, env, dir), failCode('TOKEN_FILE_UNREADABLE'));
});

test('empty environment settings fall through to defaults, config and a nonempty token file', t => {
  const dir = temp(t);
  const env = { SAGNEX_V3_CONFIG: '', SAGNEX_V3_URL: '', SAGNEX_V3_TOKEN: '', SAGNEX_V3_TOKEN_FILE: '' };
  const defaults = loadConfig({}, env, dir);
  assert.equal(defaults.url, 'http://127.0.0.1:4317');
  assert.deepEqual(defaults.source, { config: 'default', url: 'default', token: 'none' });

  const configDir = join(dir, '.config', 'sagnex-v3');
  mkdirSync(configDir, { recursive: true });
  const token = randomUUID(), fileToken = randomUUID();
  put(join(configDir, 'config.json'), { url: 'http://127.0.0.1:1111', token });
  const fallback = loadConfig({}, env, dir);
  assert.equal(fallback.url, 'http://127.0.0.1:1111');
  assert.ok(fallback.token === token);
  assert.deepEqual(fallback.source, { config: 'default', url: 'config', token: 'config' });

  const tokenFile = join(dir, 'mcp.token');
  writeFileSync(tokenFile, fileToken);
  const preferred = loadConfig({}, { ...env, SAGNEX_V3_TOKEN_FILE: tokenFile }, dir);
  assert.ok(preferred.token === fileToken);
  assert.equal(preferred.source.token, 'env:file');
});

test('rejects non-HTTP, embedded credentials, invalid tokens and timeouts without reflecting input', async t => {
  const f = await fixture(t);
  const value = randomUUID();
  f.forbidden.push(value);
  for (const url of ['file:///no', 'not-a-url', 'ftp://localhost/', 'http://localhost/?q=x']) {
    assert.throws(() => loadConfig({ url }, {}, f.dir), failCode('INVALID_URL'));
  }
  for (const url of ['https://' + value + '@localhost', 'http://user:' + value + '@localhost']) {
    const error = await f.client(['doctor', '--url', url], undefined, 1);
    assert.equal(error.errorCode, 'URL_CREDENTIALS_FORBIDDEN');
  }
  assert.throws(() => loadConfig({ token: value + '\ninvalid' }, {}, f.dir), failCode('INVALID_TOKEN'));
  assert.throws(() => loadConfig({ 'timeout-ms': 0 }, {}, f.dir), failCode('INVALID_TIMEOUT'));
  const bad = await f.client(['call', 'get_card', '--args', '{"x":"' + value, '--token', value], undefined, 1);
  assert.equal(bad.errorCode, 'INVALID_JSON');
});

test('doctor checks health, Focus and authenticated discovery without emitting the credential', async t => {
  const f = await fixture(t);
  const report = await f.client(['doctor']);
  assert.ok(report.ok && report.health.ok && report.focus.ok);
  assert.deepEqual(report.mcp, { ok: true, mode: 'full', toolCount: 21, serverName: 'sagnex' });
  assert.deepEqual(report.config.source, { url: 'env', token: 'env:file', config: 'default' });
});

test('doctor isolates 401 from healthy REST endpoints and redacts rejected credentials', async t => {
  const f = await fixture(t);
  const bad = randomUUID();
  f.forbidden.push(bad);
  const report = await f.client(['doctor', '--token', bad], undefined, 1);
  assert.ok(!report.ok && !report.mcp.ok && report.health.ok && report.focus.ok);
  assert.equal(report.mcp.httpStatus, 401);
  assert.equal(report.mcp.errorCode, 'AUTH_REQUIRED');
});

test('doctor reports all unreachable probes on the closed ephemeral loopback port', async t => {
  const f = await fixture(t);
  await f.stop();
  const report = await f.client(['doctor', '--timeout-ms', '1200'], undefined, 1);
  assert.equal(report.ok, false);
  for (const part of [report.health, report.focus, report.mcp]) {
    assert.equal(part.errorCode, 'UNREACHABLE');
    assert.ok(part.retryable);
  }
});

test('timeout aborts a real stalled HTTP request', async t => {
  const f = await fixture(t);
  f.app.server.removeListener('request', f.app.requestHandler);
  f.app.server.on('request', () => {});
  const result = await doctor(loadConfig({ 'timeout-ms': 80 }, f.env, f.dir));
  for (const part of [result.health, result.focus, result.mcp]) assert.equal(part.errorCode, 'TIMEOUT');
});

test('Focus caches weak ETags per URL, survives a 304, changes variants and invalidates after edits', async t => {
  const f = await fixture(t);
  await project(f, { context: 'Context' });
  const path = join(f.dir, 'views', 'cache.json');
  const args = ['focus', '--include-notes=true', '--include-paused=false', '--timezone=Asia/Shanghai', '--cache-file', path];
  const first = await f.client(args);
  assert.equal(first.notModified, false);
  assert.match(first.etag, /^W\/"focus-/);
  assert.equal(first.view.inProgressCards[0].focusTask.latestNotePreview, 'Context');
  assert.equal(first.view.meta.timezone, 'Asia/Shanghai');
  assert.deepEqual(await f.client(args), { ...first, notModified: true });
  const other = await f.client(['focus', '--cache-file', path, '--include-notes=false']);
  assert.equal(other.notModified, false);
  assert.equal(other.view.inProgressCards[0].focusTask.latestNotePreview, null);
  assert.notEqual(other.etag, first.etag);
  await project(f, { title: 'Second' });
  assert.equal((await getFocus(f.config, { cacheFile: path, includeNotes: false })).view.inProgressCards.length, 2);
  assert.ok(!raw(path).includes(f.config.token));
  const invalid = await f.client(['focus', '--timezone=Invalid/Zone'], undefined, 1);
  assert.equal(invalid.httpStatus, 400);
});

const reads = ['get_focus', 'get_card', 'get_catalog', 'workspace_summary', 'query_cards', 'search_workspace', 'review_past'];
const writes = ['create_card', 'plan_stream', 'manage_card', 'manage_stream', 'write_task', 'task_status',
  'manage_note', 'manage_dependency', 'manage_soft_link', 'manage_tag', 'set_card_tags', 'manage_filter'];
for (const [mode, expected] of [
  ['readonly', reads], ['standard', [...reads, ...writes]], ['full', [...reads, ...writes, 'preview_change', 'confirm_change']],
]) {
  test(mode + ' exposes exactly ' + expected.length + ' named tools, resources and mode-specific prompts', async t => {
    const f = await fixture(t, mode);
    const tools = await f.client(['tools']);
    assert.deepEqual(tools.map(tool => tool.name).sort(), [...expected].sort());
    assert.ok(tools.every(tool => tool.description && Object.keys(tool).length === 2));
    const { resources } = await rpc(f.config, 'resources/list');
    assert.deepEqual(resources.map(r => r.uri).sort(),
      ['sagnex://focus/current', 'sagnex://tags/catalog', 'sagnex://workspace/summary']);
    const { resourceTemplates } = await rpc(f.config, 'resources/templates/list');
    assert.deepEqual(resourceTemplates.map(r => r.uriTemplate), ['sagnex://cards/{id}']);
    const { prompts } = await rpc(f.config, 'prompts/list');
    assert.deepEqual(prompts.map(p => p.name).sort(), mode === 'readonly'
      ? ['daily_focus_brief', 'review_card'] : ['daily_focus_brief', 'plan_project_dag', 'review_card']);
  });
}

test('tools --schemas includes the server input schemas alongside names and descriptions', async t => {
  const f = await fixture(t);
  const { tools } = await rpc(f.config, 'tools/list');
  const detailed = await f.client(['tools', '--schemas']);
  assert.deepEqual(detailed, tools.map(({ name, description, inputSchema }) => ({ name, description, inputSchema })));
  assert.equal((await f.client(['summary', '--schemas'], undefined, 1)).errorCode, 'INVALID_FLAG');
});

test('SSE handles split UTF-8, CRLF, multiline data, notifications and an open stream with JSON text content', async t => {
  const f = await fixture(t);
  let cancelled = false;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, f.app.baseUrl + '/mcp');
    const { id } = JSON.parse(init.body);
    const packet = JSON.stringify({ id, jsonrpc: '2.0', result: { content: [{ type: 'text', text: '{"ok":"进展"}' }] } });
    const event = ': keepalive\r\n\r\nevent: message\ndata: {"method":"notifications/progress"}\n\n' +
      'data: ' + packet.replace(',"result"', ',\r\ndata: "result"') + '\r\n\r\n';
    return new Response(new ReadableStream({
      start(controller) {
        for (const byte of new TextEncoder().encode(event)) controller.enqueue(Uint8Array.of(byte));
      },
      cancel() { cancelled = true; },
    }), { headers: { 'content-type': 'text/event-stream; charset=UTF-8' } });
  });
  assert.deepEqual(await f.tool('workspace_summary'), { ok: '进展' });
  assert.ok(cancelled);
});

test('MCP prefers structured results and redacts server-reflected token values, even in conflict data', async t => {
  const f = await fixture(t);
  const { token } = f.config;
  const results = [
    { structuredContent: { ok: true }, content: [{ type: 'text', text: 'invalid' }] },
    { isError: true, structuredContent: { errorCode: 'CONFLICT_REV', httpStatus: 409,
      conflicts: [{ current: token, proposed: 'Bearer ' + token }], nextAction: 'reread_and_review', retryable: false } },
  ];
  t.mock.method(globalThis, 'fetch', async (_, init) => Response.json({
    id: JSON.parse(init.body).id, result: results.shift(),
  }));
  assert.deepEqual(await f.tool('workspace_summary'), { ok: true });
  await assert.rejects(f.tool('manage_card'), error => {
    assert.ok(!JSON.stringify(error).includes(token) && !error.message.includes(token));
    return error.httpStatus === 409 && error.conflicts.length === 1 && !error.retryable;
  });
});

test('call preserves read arguments from flags, files and stdin, and shortcuts use the same projections', async t => {
  const f = await fixture(t);
  const { cardId, taskId } = await project(f, { task: 'Review manuscript', context: 'Context' });
  const path = join(f.dir, 'args.json');
  put(path, { cardId });
  const summary = await f.client(['call', 'workspace_summary']);
  assert.equal(summary.mode, 'full');
  assert.deepEqual((await f.client(['summary'])).counts, summary.counts);
  const focus = await f.client(['call', 'get_focus', '--args', '{"includeNotes":true}']);
  assert.equal(focus.view.inProgressCards[0].focusTask.latestNotePreview, 'Context');
  const card = await f.client(['call', 'get_card', '--input-file', path]);
  assert.ok(card.meta.readToken);
  assert.equal(card.streams[0].tasks[0].id, taskId);
  assert.deepEqual((await f.client(['card', cardId])).notes, card.notes);
  const results = await f.client(['call', 'search_workspace'], { keyword: 'manuscript' });
  assert.equal(results.hits[0].targetId, taskId);
  assert.deepEqual((await f.client(['search', 'manuscript'])).hits, results.hits);
  assert.equal((await f.client(['call', 'get_card', '--input-file', path, '--args', '{}'], null, 1)).errorCode,
    'AMBIGUOUS_INPUT');
});

test('call generates IDs only on request, preserves supplied IDs and replays without creating duplicate cards', async t => {
  const f = await fixture(t);
  const cli = ['call', 'create_card'];
  const input = { title: 'Pilot' };
  assert.equal((await f.client(cli, input, 1)).ok, false);
  const made = await f.client([...cli, '--auto-request-id'], input);
  assert.ok(made.cardId);
  const row = f.app.db.raw.prepare('SELECT clientRequestId FROM mcp_requests').get();
  assert.match(row.clientRequestId, /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/);
  const exact = { ...input, clientRequestId: row.clientRequestId };
  assert.deepEqual(await f.client(cli, exact), made);
  assert.deepEqual(await f.client([...cli, '--auto-request-id'], exact), made);
  assert.equal((await f.client(cli, { ...exact, title: 'Another' }, 1)).errorCode, 'KEY_REUSED');
  assert.equal(f.app.db.readAllEntities().cards.length, 1);
});

test('plan_stream builds a connected DAG and manage_note uses the task guard and returns an idempotent receipt', async t => {
  const f = await fixture(t, 'standard');
  const { cardId } = await f.client(['call', 'create_card', '--auto-request-id'], { title: 'Workshop' });
  const args = {
    cardId, title: 'Prepare', readToken: (await f.card(cardId)).meta.readToken, clientRequestId: randomUUID(),
    tasks: [{ key: 'a', title: 'Outline' }, { key: 'b', title: 'Deliver' }], edges: [{ from: 'a', to: 'b' }],
  };
  const dag = await f.client(['call', 'plan_stream'], args);
  assert.deepEqual(await f.client(['call', 'plan_stream'], args), dag);
  const card = await f.card(cardId);
  assert.equal(card.hardLinks[0].fromTaskId, dag.taskIds.a);
  assert.equal(card.hardLinks[0].toTaskId, dag.taskIds.b);
  assert.equal(card.blockedTasks.length, 1);
  const note = { action: 'create', targetType: 'task', targetId: dag.taskIds.b, content: 'Agenda ready' };
  await assert.rejects(f.write('manage_note', note), failCode('INVALID_INPUT'));
  const input = { ...note, readToken: card.meta.readToken, clientRequestId: randomUUID() };
  const result = await f.client(['call', 'manage_note'], input);
  assert.equal(result.receipt.status, 'applied');
  assert.deepEqual(await f.client(['call', 'manage_note'], input), result);
  const updated = await f.card(cardId);
  assert.equal(updated.notes.length, 1);
  assert.equal(updated.notes[0].id, result.noteId);
  assert.equal(updated.notes[0].targetId, dag.taskIds.b);
});

test('a real web edit wins over a stale MCP readToken with three-way 409 details', async t => {
  const f = await fixture(t);
  const { cardId, taskId } = await project(f, { status: 'todo', task: 'Before' });
  const { readToken } = (await f.card(cardId)).meta;
  const { workspaceId, deviceId } = f.app.db.readWorkspaceMeta();
  const human = await fetch(f.app.baseUrl + '/api/ops', {
    method: 'POST', headers: { 'content-type': 'application/json', 'x-window-id': 'human' },
    body: JSON.stringify({ workspaceId, deviceId, opId: randomUUID(), createdAt: f.now(), kind: 'task.update',
      expected: [{ entityType: 'task', entityId: taskId, rev: 1 }], payload: { taskId, title: 'Human' } }),
  });
  assert.equal(human.status, 200);
  await human.json();
  const args = { clientRequestId: randomUUID(), readToken, taskId, action: 'update', title: 'Agent' };
  const error = await f.client(['call', 'write_task'], args, 1);
  assert.equal(error.errorCode, 'CONFLICT_REV');
  assert.equal(error.httpStatus, 409);
  assert.equal(error.nextAction, 'reread_and_review');
  assert.equal(error.retryable, false);
  assert.equal(error.baselineUnavailable, false);
  assert.deepEqual(error.diff, [{ field: 'title', before: 'Before', current: 'Human', proposed: 'Agent' }]);
  assert.deepEqual(error.conflicts, error.diff);
  assert.deepEqual(await f.client(['call', 'write_task'], args, 1), error);
  assert.equal((await f.card(cardId)).streams[0].tasks[0].title, 'Human');
});

test('L3 pause preview is read-only until confirmed, then replays only the exact intent', async t => {
  const f = await fixture(t);
  const { cardId, taskId } = await project(f);
  const preview = await f.client(['call', 'preview_change'], { kind: 'task.batchPause', cardId, taskIds: [taskId] });
  assert.ok(preview.allowed && preview.readyToConfirm && preview.confirmToken);
  assert.deepEqual(preview.impact.targetTaskIds, [taskId]);
  assert.equal((await f.card(cardId)).streams[0].tasks[0].status, 'in_progress');
  const input = { confirmToken: preview.confirmToken, clientRequestId: randomUUID() };
  const result = await f.client(['call', 'confirm_change'], input);
  assert.equal(result.batchId, preview.impact.batchId);
  assert.equal((await f.card(cardId)).streams[0].tasks[0].status, 'paused');
  assert.deepEqual(await f.client(['call', 'confirm_change'], input), result);
  await assert.rejects(f.write('confirm_change', { confirmToken: preview.confirmToken }),
    { errorCode: 'CONFLICT_REV', reason: 'CONFIRM_TOKEN_ALREADY_USED' });
});

test('L3 rejects missing selection, missing confirmation, unapproved cascade and expired tickets', async t => {
  const f = await fixture(t);
  const { cardId, taskId } = await project(f, { context: 'Keep me' });
  const preview = { kind: 'task.batchPause', cardId };
  await assert.rejects(f.tool('preview_change', preview), failCode('INVALID_INPUT'));
  const missing = await f.client(['call', 'confirm_change'], { clientRequestId: randomUUID() }, 1);
  assert.equal(missing.ok, false);
  const deletion = await f.tool('preview_change', { kind: 'task.delete', taskId });
  assert.ok(deletion.requiresCascadeAcknowledgement);
  await assert.rejects(f.write('confirm_change', { confirmToken: deletion.confirmToken }),
    { reason: 'CASCADE_ACKNOWLEDGEMENT_REQUIRED' });
  const pause = await f.tool('preview_change', { ...preview, allInProgress: true });
  f.advance(10 * 60_000 + 1);
  const error = await f.client(['call', 'confirm_change', '--auto-request-id'], { confirmToken: pause.confirmToken }, 1);
  assert.equal(error.errorCode, 'CONFLICT_REV');
  assert.equal(error.reason, 'CONFIRM_TOKEN_EXPIRED_OR_INVALID');
  assert.equal(error.nextAction, 'preview_change');
  assert.equal((await f.card(cardId)).streams[0].tasks[0].status, 'in_progress');
});

test('real response content containing the configured credential is redacted on stdout and in Focus cache', async t => {
  const f = await fixture(t);
  const { cardId } = await project(f, { task: 'Do not expose ' + f.config.token });
  const card = await f.client(['card', cardId]);
  assert.match(card.streams[0].tasks[0].title, /REDACTED/);
  const path = join(f.dir, 'cache.json');
  await f.client(['focus', '--cache-file', path]);
  assert.ok(!raw(path).includes(f.config.token));
  assert.equal((await f.bridge(['pull', 'inspect'])).plan.blocks.length, 1);
});

test('bridge uses only the specified ledger and CLI overrides, with platform-specific defaults', t => {
  const dir = temp(t);
  const base = bridgeOptions({}, {}, dir);
  assert.equal(base.ledgerPath, join(dir, '.local', 'share', 'sagnex-v3-slip-bridge', 'ledger.json'));
  assert.equal(base.slipCLI, slipCLI);
  assert.equal(bridgeOptions({}, { LOCALAPPDATA: dir }, dir).ledgerPath, join(dir, 'SagnexV3SlipBridge', 'ledger.json'));
  const env = { SAGNEX_V3_SLIP_LEDGER: join(dir, 'env.json'), SAGNEX_SLIP_CLI_PATH: 'env', SAGNEX_SLIP_DATA_DIR: dir };
  assert.deepEqual(bridgeOptions({}, env), { ledgerPath: env.SAGNEX_V3_SLIP_LEDGER, slipCLI: 'env', dataDir: dir });
  const ledgerPath = join(dir, 'cli.json');
  const dataDir = join(dir, 'Slip');
  assert.deepEqual(bridgeOptions({ 'ledger-path': ledgerPath, 'slip-cli': slipCLI, 'slip-data-dir': dataDir }, env),
    { ledgerPath, slipCLI, dataDir });
});

test('Clean Paper strips UUIDs, DSL, hidden controls and line breaks, and drops whole sensitive lines', () => {
  const rawText = '  完成 #1 ' + randomUUID().toUpperCase() + ' !done\r\n!local !SYNC #99\t初稿\u0000\u202e  ';
  assert.equal(cleanPaper(rawText), '完成 初稿');
  assert.equal(cleanPaper('a' + randomUUID() + 'b'), 'a b');
  assert.equal(cleanPaper('!done#1'), '');
  assert.equal(cleanPaper('!done#72'), '');
  assert.equal(cleanPaper('!sync!local'), '');
  const key = randomUUID();
  for (const text of [secret, 'API_KEY=abcdef', 'api-key: value', 'Bearer abcd1234', '-----BEGIN RSA PRIVATE KEY-----',
    'password = sample', 'ghp_1234567890123456', 'AIzaSy123456789012345', 'secret_key = hidden',
    'https://someone:pass@localhost', 'token: abcde', 'foo ' + key, '密码：隐藏字段']) {
    assert.ok(isSensitive(text, key));
    assert.ok(cleanPaper('prefix ' + text, key) === '');
  }
  assert.equal(cleanPaper('Review the API guide'), 'Review the API guide');
});

test('plan skips a sensitive combined title without leaving a binding or an empty section', () => {
  const card = { id: randomUUID(), title: 'Bearer', focusTask: { id: randomUUID(), title: 'Auth' } };
  const plan = buildPlan({ inProgressCards: [], pausedCards: [card], upcomingDue: [] });
  assert.deepEqual(plan.blocks.map(b => b.text), ['今日推进']);
  assert.deepEqual(validatePlan(plan), {});
});

test('plan caps active, paused and distinct due items, leaving card-only due dates unbound', () => {
  const cards = Array.from({ length: 12 }, (_, i) => ({
    id: randomUUID(), title: 'Group ' + i, focusTask: { id: randomUUID(), title: 'Review ' + i, latestNotePreview: 'OK' },
  }));
  const due = cards.map(c => ({ kind: 'task', cardId: c.id, id: c.focusTask.id, title: c.focusTask.title, label: '明天' }));
  const extra = { kind: 'card', cardId: randomUUID(), title: 'Deadline', label: '今天' };
  const view = { inProgressCards: cards.slice(0, 6), pausedCards: cards.slice(6),
    upcomingDue: [due[0], due[6], extra, due[10], due[11]] };
  const plan = buildPlan(view);
  validatePlan(plan);
  const { blocks, bindings } = plan;
  assert.deepEqual(blocks.filter(b => b.type === 'heading').map(b => b.text), ['今日推进', '顺手推进', '近期截止']);
  assert.equal(blocks.filter(b => b.indent === 1).length, 8);
  assert.equal(blocks.filter(b => b.type === 'check').length, 9);
  assert.equal(new Set(Object.values(bindings).map(b => b.taskId)).size, 9);
  assert.equal(blocks.at(-2).text, 'Deadline（今天）');
  assert.equal(bindings[blocks.at(-2).id], undefined);
  assert.equal(bindings[blocks.at(-1).id].taskId, due[10].id);
  assert.doesNotMatch(JSON.stringify(blocks), markers);
});

test('real pull inspect and stdin apply keep identifiers private, sanitize context and commit the exact Slip baseline', async t => {
  const f = await fixture(t);
  const idText = randomUUID();
  const target = await project(f, { title: '课题 #1 !sync ' + idText, task: '写作 !done ' + randomUUID(),
    dueAt: '2026-12-27', context: '整理 #22 !local\n' + idText + ' 完毕' });
  await project(f, { title: 'Temporarily paused', task: 'Edit', status: 'paused', context: secret });
  await project(f, { title: 'Due soon', task: 'Invoice', status: 'todo', dueAt: '2026-12-27' });
  await project(f, { title: 'Sensitive', task: secret });
  const initial = await f.bridge(['status']);
  assert.deepEqual(initial, { lastSyncedRev: null, bindingCount: 0, pullGen: 0, pendingCount: 0, ackedCount: 0 });
  const inspection = await f.bridge(['pull', 'inspect']);
  assert.ok(inspection.canAutoReplace);
  assert.equal(inspection.expectedRev, f.today().rev);
  assert.equal(inspection.expectedToken, f.today().casToken);
  const { plan } = inspection;
  assert.doesNotMatch(JSON.stringify(plan.blocks), markers);
  assert.deepEqual(plan.blocks.filter(b => b.type === 'heading').map(b => b.text), ['今日推进', '顺手推进', '近期截止']);
  assert.equal(plan.blocks.filter(b => b.type === 'check').length, 3);
  const id = plan.blocks[1].id;
  assert.deepEqual(plan.bindings[id], { ...target, expectedRev: 2 });
  assert.equal(plan.blocks[1].text, '课题 · 写作');
  assert.deepEqual(plan.blocks[2], { id: id + '_ctx', type: 'text', indent: 1, text: '上次进展：整理 完毕' });
  const result = await f.bridge(['pull', 'apply'], proposal(inspection));
  const doc = f.today(), ledger = f.ledger();
  assert.equal(result.lastSyncedRev, doc.rev);
  assert.equal(doc.rev, inspection.expectedRev + 1);
  assert.equal(ledger.pullGen, 1);
  assert.equal(ledger.baselineHash, doc.contentHash);
  assert.deepEqual(ledger.baselineBlocks, doc.blocks);
  assert.deepEqual(ledger.blockBindings, plan.bindings);
  assert.deepEqual(ledger.seededBlockIds, doc.blocks.map(block => block.id));
  assert.doesNotMatch(JSON.stringify(doc.blocks), markers);
  assert.doesNotMatch(doc.markdown, markers);
  assert.ok(!raw(f.options.ledgerPath).includes(secret));
  assert.deepEqual(readdirSync(dirname(f.options.ledgerPath)), ['ledger.json']);
  assert.ok((await f.bridge(['pull', 'inspect'])).canAutoReplace);
  assert.equal((await f.pull()).pullGen, 2);
});

test('pull apply rejects every unclean block and dangling bindings before replacing paper, even with force', async t => {
  const f = await fixture(t);
  const input = proposal(await f.bridge(['pull', 'inspect']));
  for (const text of [randomUUID(), '#3', '!done', '!sync', '!local', secret, 'line\nbreak', 'password=x']) {
    const dirty = { ...input, blocks: [{ id: 'b_sample', type: 'check', text }] };
    const error = await f.bridge(['pull', 'apply', '--force'], dirty, 1);
    assert.equal(error.errorCode, 'UNCLEAN_PAPER');
  }
  const invalid = await f.bridge(['pull', 'apply'], { ...input, bindings: { missing: { cardId: 'c', taskId: 't' } } }, 1);
  assert.equal(invalid.errorCode, 'INVALID_BINDING');
  assert.equal(f.today().rev, input.expectedRev);
  assert.equal(existsSync(f.options.ledgerPath), false);
});

test('first pull never silently replaces existing freehand paper and force retains Slip history', async t => {
  const f = await fixture(t);
  const before = f.patch(f.today(), [insert(null, 'private', 'personal reminder', 0)]);
  const inspect = await f.bridge(['pull', 'inspect']);
  assert.equal(inspect.reason, 'LOCAL_EDITS_PRESENT');
  assert.equal(inspect.canAutoReplace, false);
  const blocked = await f.bridge(['pull', 'apply', '--from-focus'], undefined, 1);
  assert.equal(blocked.errorCode, inspect.reason);
  const invalid = await f.bridge(['pull', 'apply', '--from-focus', '--force'], undefined, 1);
  assert.equal(invalid.errorCode, 'INVALID_FLAG');
  assert.equal(f.today().contentHash, before.contentHash);
  await f.bridge(['pull', 'apply', '--force'], proposal(inspect));
  assert.equal(f.today().rev, before.rev + 1);
  assert.equal(readdirSync(join(f.options.dataDir, 'archive')).length, 1);
});

test('local edits, pending mapped progress and stale CAS each prevent an unreviewed overwrite', async t => {
  const f = await morning(t);
  const input = proposal(await f.bridge(['pull', 'inspect']));
  for (const stale of [{ expectedRev: input.expectedRev - 1 }, { expectedToken: 'stale' }]) {
    assert.equal((await f.bridge(['pull', 'apply', '--force'], { ...input, ...stale }, 1)).errorCode, 'STALE_CAS');
  }
  const edited = f.patch(f.doc, [insert(f.ctx, 'memo', '打电话', 0)]);
  assert.equal((await f.bridge(['pull', 'apply'], input, 1)).errorCode, 'STALE_CAS');
  let inspect = await f.bridge(['pull', 'inspect']);
  assert.equal(inspect.reason, 'LOCAL_EDITS_PRESENT');
  assert.equal(inspect.canAutoReplace, false);
  assert.equal((await f.bridge(['pull', 'apply'], proposal(inspect), 1)).errorCode, 'LOCAL_EDITS_PRESENT');
  const progress = f.patch(edited, [tick(f.id)]);
  inspect = await f.bridge(['pull', 'inspect']);
  assert.equal(inspect.reason, 'PENDING_UNSYNCED_PROGRESS');
  assert.equal(inspect.canAutoReplace, false);
  assert.equal((await f.bridge(['pull', 'apply', '--from-focus'], undefined, 1)).errorCode, inspect.reason);
  assert.equal(f.today().contentHash, progress.contentHash);
  assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
});

async function assertTodayGuard(f, reason) {
  const before = f.today(), ledger = f.ledger();
  const inspect = await f.bridge(['pull', 'inspect']);
  assert.equal(inspect.expectedRev, before.rev);
  assert.equal(inspect.canAutoReplace, false);
  assert.equal(inspect.reason, reason);
  for (const [args, input] of [
    [['pull', 'apply', '--force'], proposal(inspect)], [['push', 'collect']], [['push', 'commit', '--all-safe']],
  ]) {
    const error = await f.bridge(args, input, 1);
    assert.equal(error.errorCode, reason);
  }
  assert.deepEqual(f.today(), before);
  assert.deepEqual(f.ledger(), ledger);
}

test('archived today blocks inspect, forced pull, collect and commit even with mapped progress', async t => {
  const f = await morning(t);
  const progress = f.patch(f.doc, [tick(f.id)]);
  f.slip(['archive'], change(progress, { archived: true }));
  assert.equal(f.today().archived, true);
  await assertTodayGuard(f, 'TODAY_ARCHIVED');
  assert.equal((await f.card(f.cardId)).notes.length, 1);
});

test('archiving today after a note is accepted preserves the receipt but blocks baseline advancement', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [tick(f.id)]);
  const [item] = actions(await f.collect());
  const original = globalThis.fetch;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const response = await original(url, init);
    if (JSON.parse(init.body).params.name === 'manage_note') {
      f.slip(['archive'], change(doc, { archived: true }));
    }
    return response;
  });
  await assert.rejects(withLedger(f.options.ledgerPath,
    (ledger, save) => commitPush(f.config, f.options, ledger, save, {}, true)), failCode('TODAY_ARCHIVED'));
  const ledger = f.ledger();
  assert.equal(ledger.lastSyncedRev, f.doc.rev);
  assert.deepEqual(ledger.pendingKeys, {});
  assert.ok(ledger.committedKeys[item.dedupeKey]);
  assert.equal((await f.card(f.cardId)).notes.length, 2);
});

test('missing today returns NOT_FOUND on inspect, forced pull, collect and commit without recreating it', async t => {
  const f = await morning(t);
  const input = proposal(await f.bridge(['pull', 'inspect']));
  const path = join(f.options.dataDir, 'notes', 'today.json');
  const ledger = f.ledger();
  unlinkSync(path);
  for (const [args, body] of [
    [['pull', 'inspect']], [['pull', 'apply', '--force'], input], [['push', 'collect']], [['push', 'commit', '--all-safe']],
  ]) {
    const error = await f.bridge(args, body, 1);
    assert.equal(error.errorCode, 'NOT_FOUND');
  }
  assert.ok(!existsSync(path));
  assert.deepEqual(f.ledger(), ledger);
});

test('restoring an earlier today revision blocks inspect, forced pull, collect and commit', async t => {
  const f = await morning(t);
  const path = join(f.options.dataDir, 'notes', 'today.json');
  const backup = readJSON(path);
  await f.pull();
  put(path, backup);
  assert.ok(f.today().rev < f.ledger().lastSyncedRev);
  await assertTodayGuard(f, 'BASELINE_HASH_DRIFT');
});

test('same-revision hash drift hard-stops inspect, forced pull, collect and commit', async t => {
  const f = await morning(t);
  const path = join(f.options.dataDir, 'notes', 'today.json');
  const restored = readJSON(path);
  restored.blocks[0].text = 'Old backup';
  put(path, restored);
  await assertTodayGuard(f, 'BASELINE_HASH_DRIFT');
  assert.equal(f.today().rev, f.doc.rev);
  assert.equal(f.ledger().baselineHash, f.doc.contentHash);
});

test('evening loop routes checks and indented notes to separate tasks, omits unchanged seeds, and replays zero writes', async t => {
  const f = await fixture(t);
  const first = await project(f, { title: 'Drafting', task: 'Write', context: 'First seed' });
  const second = await project(f, { title: 'Revisions', task: 'Polish', context: 'Second seed' });
  await f.pull();
  const bindings = Object.entries(f.ledger().blockBindings);
  const id = target => bindings.find(([, b]) => b.taskId === target.taskId)[0];
  const doc = f.patch(f.today(), [
    tick(id(first)), insert(id(second) + '_ctx', 'progress', '已逐段校对'),
    insert('progress', 'hidden', secret), insert('hidden', 'personal', '散步', 0),
  ]);
  const result = await f.collect();
  assert.equal(result.todayRev, doc.rev);
  assert.equal(result.checkedMapped.length, 1);
  assert.equal(result.indentedNotesMapped.length, 1);
  assert.equal(result.unmappedItems.length, 1);
  const [check] = result.checkedMapped;
  assert.equal(check.taskId, first.taskId);
  assert.equal(check.blockId, id(first));
  assert.equal(check.neverAutoComplete, true);
  assert.equal(check.recommendedAction, 'add_note');
  const [note] = result.indentedNotesMapped;
  assert.equal(note.blockId, 'progress');
  assert.equal(note.taskId, second.taskId);
  assert.equal(note.content, '已逐段校对');
  assert.equal(result.unmappedItems[0].text, '散步');
  assert.deepEqual(result.sensitiveSkipped, [{ noteId: 'today', blockId: 'hidden', reason: 'SENSITIVE_TEXT' }]);
  assert.deepEqual(await f.collect(), result);
  const input = { actions: actions(result), advanceTodayRev: result.todayRev };
  const commit = await f.bridge(['push', 'commit'], input);
  assert.equal(commit.committed, 2);
  assert.ok(commit.advanced);
  const ledger = f.ledger();
  assert.equal(ledger.lastSyncedRev, doc.rev);
  assert.equal(ledger.baselineHash, doc.contentHash);
  assert.ok(!raw(f.options.ledgerPath).includes(secret));
  assert.equal(Object.keys(ledger.pendingKeys).length, 0);
  for (const item of input.actions) {
    const receipt = ledger.committedKeys[item.dedupeKey];
    assert.equal(receipt.clientRequestId, 'slip-bridge-' + item.dedupeKey);
    const card = await f.card(item.cardId);
    assert.equal(card.streams[0].tasks[0].status, 'in_progress');
    assert.equal(card.notes.length, 2);
    const stored = card.notes.find(n => n.id === receipt.sagnexNoteId);
    assert.equal(stored.targetId, item.taskId);
    assert.equal(stored.targetType, 'task');
    assert.equal(stored.content, item.content);
    assert.equal(f.app.db.raw.prepare('SELECT COUNT(*) n FROM mcp_requests WHERE clientRequestId=?')
      .get(receipt.clientRequestId).n, 1);
  }
  const again = await f.collect();
  assert.equal(actions(again).length, 0);
  assert.deepEqual(again.unmappedItems, result.unmappedItems);
  assert.deepEqual(again.sensitiveSkipped, result.sensitiveSkipped);
  const replay = await f.bridge(['push', 'commit'], input);
  assert.equal(replay.committed, 0);
  assert.equal(replay.skipped, 2);
  assert.equal((await f.bridge(['push', 'commit', '--all-safe'])).committed, 0);
  assert.equal((await f.card(first.cardId)).notes.length, 2);
  assert.equal((await f.card(second.cardId)).notes.length, 2);
});

test('edited seed becomes real progress and --all-safe creates notes without completing a task', async t => {
  const f = await morning(t);
  assert.equal(actions(await f.collect()).length, 0);
  const doc = f.patch(f.doc, [tick(f.id), edit(f.ctx, '上次进展：已重新核对')]);
  const collected = await f.collect();
  assert.equal(collected.indentedNotesMapped[0].content, '上次进展：已重新核对');
  const result = await f.bridge(['push', 'commit', '--all-safe']);
  assert.equal(result.committed, 2);
  assert.equal(result.lastSyncedRev, doc.rev);
  const card = await f.card(f.cardId);
  assert.equal(card.notes.length, 3);
  assert.equal(card.streams[0].tasks[0].status, 'in_progress');
  assert.ok(card.notes.some(n => n.content === '上次进展：已重新核对'));
  assert.equal(actions(await f.collect()).length, 0);
  assert.equal((await f.bridge(['push', 'commit', '--all-safe'])).committed, 0);
  assert.equal((await f.bridge(['pull', 'inspect'])).canAutoReplace, true);
});

test('expired snapshots fall back to read and the private baseline still suppresses untouched seeded context', async t => {
  const f = await morning(t);
  const dir = join(f.options.dataDir, '.snapshots', 'today');
  const snapshots = readdirSync(dir).filter(name => /^rev-\d+\.json$/.test(name));
  assert.ok(snapshots.length > 0);
  for (const name of snapshots) unlinkSync(join(dir, name));
  const doc = f.patch(f.doc, [tick(f.id), insert(f.ctx, 'new', 'Added after expiry')]);
  assert.throws(() => f.slip(['diff', 'today', '--since-rev', String(f.doc.rev)]), failCode('SNAPSHOT_EXPIRED'));
  const result = await f.collect();
  assert.deepEqual(result.checkedMapped.map(b => b.blockId), [f.id]);
  assert.deepEqual(result.indentedNotesMapped.map(b => b.content), ['Added after expiry']);
  assert.equal(result.unmappedItems.length, 0);
  assert.equal(result.todayRev, doc.rev);
  assert.equal((await f.bridge(['pull', 'inspect'])).reason, 'PENDING_UNSYNCED_PROGRESS');
  assert.equal((await f.bridge(['push', 'commit', '--all-safe'])).committed, 2);
  assert.equal(actions(await f.collect()).length, 0);
});

test('ack-local acknowledges only exact freehand versions on today and scratch and never creates Sagnex notes', async t => {
  const f = await morning(t);
  f.patch(f.doc, [insert(f.ctx, 'personal', 'Buy tea', 0)]);
  const scratch = f.patch(f.slip(['read', 'scratch']), [
    insert(null, 'personal', 'Buy tea', 0), insert('personal', 'redact', secret),
  ]);
  const result = await f.collect();
  assert.deepEqual(result.unmappedItems.map(i => i.noteId), ['today', 'scratch']);
  assert.equal(result.sensitiveSkipped.length, 1);
  assert.equal(result.sensitiveSkipped[0].noteId, 'scratch');
  const items = result.unmappedItems.map(({ noteId, blockId, dedupeKey }) => ({ noteId, blockId, dedupeKey }));
  assert.notEqual(items[0].dedupeKey, items[1].dedupeKey);
  const invalid = await f.bridge(['push', 'ack-local'], { items: [{ ...items[0], noteId: 'scratch' }] }, 1);
  assert.equal(invalid.errorCode, 'INVALID_ACK');
  assert.equal((await f.bridge(['push', 'ack-local'], { items })).acknowledged, 2);
  assert.equal((await f.bridge(['push', 'ack-local'], { items })).acknowledged, 0);
  assert.equal((await f.bridge(['status'])).ackedCount, 2);
  assert.deepEqual((await f.collect()).unmappedItems, []);
  f.patch(scratch, [edit('personal', 'Buy coffee', 0)]);
  assert.deepEqual((await f.collect()).unmappedItems.map(i => i.text), ['Buy coffee']);
  assert.equal((await f.card(f.cardId)).notes.length, 1);
});

test('collect reads scratch directly even when its original snapshot is corrupt', async t => {
  const f = await morning(t);
  f.patch(f.slip(['read', 'scratch']), [insert(null, 'local', 'Buy tea', 0)]);
  put(join(f.options.dataDir, '.snapshots', 'scratch', 'rev-000001.json'), { invalid: true });
  assert.throws(() => f.slip(['diff', 'scratch', '--since-rev', '1']), failCode('INVALID_DOCUMENT'));
  assert.deepEqual((await f.collect()).unmappedItems.map(item => item.text), ['Buy tea']);
});

test('collect works when scratch is absent and new freehand checks are never auto-bound', async t => {
  const f = await morning(t);
  unlinkSync(join(f.options.dataDir, 'notes', 'scratch.json'));
  f.slip(['append'], change(f.doc, { blocks: [{ type: 'check', checked: true, text: 'Local only' }] }));
  const collected = await f.collect();
  assert.equal(collected.unmappedItems.length, 1);
  assert.equal(collected.unmappedItems[0].text, 'Local only');
  assert.equal(actions(collected).length, 0);
  assert.equal((await f.bridge(['push', 'commit', '--all-safe'])).committed, 0);
  assert.equal((await f.card(f.cardId)).notes.length, 1);
});

test('commit rejects forged targets, mismatched blocks, altered keys, stale progress and secrets before any writes', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [tick(f.id), insert(f.ctx, 'new', 'Review results')]);
  const result = await f.collect();
  const [check, note] = actions(result);
  for (const altered of [{ cardId: randomUUID() }, { taskId: randomUUID() }, { blockId: f.ctx },
    { noteId: 'scratch' }, { dedupeKey: 'f'.repeat(64) }, { content: 'Altered non-sensitive text' }, { content: secret }]) {
    const error = await f.bridge(['push', 'commit'], { actions: [check, { ...note, ...altered }] }, 1);
    assert.equal(error.errorCode, altered.content === secret ? 'SENSITIVE_TEXT' : 'UNBOUND_OR_STALE_ACTION');
  }
  f.patch(doc, [edit('new', 'Changed before commit')]);
  const stale = await f.bridge(['push', 'commit'], { actions: [note] }, 1);
  assert.equal(stale.errorCode, 'UNBOUND_OR_STALE_ACTION');
  assert.equal((await f.card(f.cardId)).notes.length, 1);
  assert.equal(Object.keys(f.ledger().committedKeys).length, 0);
});

test('partial selection, missing advanceTodayRev and mismatched revision never advance the baseline', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [tick(f.id), insert(f.ctx, 'added', 'Ready for review')]);
  const [check, note] = actions(await f.collect());
  const first = await f.bridge(['push', 'commit'], { actions: [check, check], advanceTodayRev: doc.rev });
  assert.equal(first.committed, 1);
  assert.equal(first.advanced, false);
  assert.deepEqual(actions(await f.collect()), [note]);
  const second = await f.bridge(['push', 'commit'], { actions: [note] });
  assert.equal(second.advanced, false);
  assert.equal((await f.bridge(['push', 'commit'], { actions: [], advanceTodayRev: f.doc.rev })).advanced, false);
  assert.equal(f.ledger().baselineHash, f.doc.contentHash);
  assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
  assert.equal((await f.bridge(['push', 'commit'], { actions: [], advanceTodayRev: doc.rev })).advanced, true);
  assert.equal(f.ledger().baselineHash, doc.contentHash);
  assert.deepEqual(f.ledger().baselineBlocks, doc.blocks);
  assert.equal((await f.card(f.cardId)).notes.length, 3);
});

for (const kind of ['card', 'stream']) {
  test('archived ' + kind + ' blocks a note before journaling and permits the same request after restore', async t => {
    const f = await morning(t);
    const doc = f.patch(f.doc, [tick(f.id)]);
    const input = { actions: actions(await f.collect()), advanceTodayRev: doc.rev };
    const key = input.actions[0].dedupeKey;
    const requestId = 'slip-bridge-' + key;
    const detail = await f.card(f.cardId);
    const target = kind === 'card' ? { cardId: f.cardId } : { streamId: detail.streams[0].id };
    await f.write('manage_' + kind, { ...target, action: 'archive', readToken: detail.meta.readToken });

    const error = await f.bridge(['push', 'commit'], input, 1);
    assert.deepEqual(error, { ok: false, errorCode: 'ARCHIVED_READONLY', httpStatus: 409, retryable: false });
    assert.deepEqual(f.ledger().pendingKeys, {});
    assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
    assert.equal(f.app.db.raw.prepare('SELECT COUNT(*) n FROM mcp_requests WHERE clientRequestId=?').get(requestId).n, 0);
    const archived = await f.card(f.cardId);
    assert.equal(archived.notes.length, 1);
    await f.write('manage_' + kind, { ...target, action: 'restore', readToken: archived.meta.readToken });

    const retry = await f.bridge(['push', 'commit'], input);
    assert.equal(retry.committed, 1);
    assert.ok(retry.advanced);
    assert.equal(f.ledger().committedKeys[key].clientRequestId, requestId);
    assert.deepEqual(f.ledger().pendingKeys, {});
    assert.equal((await f.card(f.cardId)).notes.length, 2);
    assert.equal((await f.pull()).pullGen, 2);
  });
}

test('readonly server rejects manage_note without leaving a pending key that blocks a reviewed pull', async t => {
  const f = await morning(t);
  f.patch(f.doc, [tick(f.id)]);
  // Reopen the seeded temporary workspace with the same credentials but no write tools.
  await f.stop();
  const mcp = loadMcpConfig({ SAGNEX_MCP_TOKEN_FILE: f.tokenFile, SAGNEX_MCP_MODE: 'readonly' });
  const server = await startSagnexServer({ mcp, host: '127.0.0.1', port: 0, dataDir: dirname(f.app.dbPath), now: f.now });
  try {
    const url = ['--url', server.baseUrl];
    assert.equal((await f.client(['summary', ...url])).mode, 'readonly');
    const error = await f.bridge(['push', 'commit', '--all-safe', ...url], undefined, 1);
    assert.equal(error.errorCode, 'MCP_RPC_ERROR');
    assert.deepEqual(f.ledger().pendingKeys, {});
    assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
    assert.equal((await f.client(['card', f.cardId, ...url])).notes.length, 1);
    const inspect = await f.bridge(['pull', 'inspect', ...url]);
    assert.equal(inspect.reason, 'PENDING_UNSYNCED_PROGRESS');
    const applied = await f.bridge(['pull', 'apply', '--force', ...url], proposal(inspect));
    assert.equal(applied.pullGen, 2);
  } finally {
    await server.close();
  }
});

test('explicit note rejections clear the intent while 5xx and ambiguous replies retain it for replay', async t => {
  const f = await morning(t);
  f.patch(f.doc, [tick(f.id)]);
  const [item] = actions(await f.collect());
  const original = globalThis.fetch;
  const httpError = (status, errorCode) => () => Response.json({ errorCode }, { status });
  for (const [code, reply, pending] of [
    ['AUTH_REQUIRED', httpError(401, 'AUTH_REQUIRED'), false],
    ['PERMISSION_DENIED', httpError(403, 'PERMISSION_DENIED'), false],
    ['MCP_TOOL_ERROR', id => Response.json({ id, result: { isError: true } }), false],
    ['MCP_TOOL_ERROR', httpError(500, 'MCP_TOOL_ERROR'), true],
    ['UNAVAILABLE', httpError(503, 'UNAVAILABLE'), true],
    ['HTTP_ERROR', httpError(502), true],
    ['TIMEOUT', httpError(408, 'TIMEOUT'), true],
    ['INVALID_MCP_RESPONSE', () => Response.json({}), true],
    ['OUTCOME_UNKNOWN', id => Response.json({ id, result: { structuredContent: {} } }), true],
  ]) {
    const intercepted = t.mock.method(globalThis, 'fetch', async (url, init) => {
      const { id, params } = JSON.parse(init.body);
      return params.name === 'manage_note' ? reply(id) : original(url, init);
    });
    await assert.rejects(withLedger(f.options.ledgerPath,
      (ledger, save) => commitPush(f.config, f.options, ledger, save, {}, true)), failCode(code));
    intercepted.mock.restore();
    assert.deepEqual(Object.keys(f.ledger().pendingKeys), pending ? [item.dedupeKey] : [], code);
  }
  assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
  assert.equal((await f.bridge(['push', 'commit', '--all-safe'])).committed, 1);
  assert.deepEqual(f.ledger().pendingKeys, {});
});

test('lost second MCP reply preserves the first receipt and replays the identical second request after a task edit', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [tick(f.id), insert(f.ctx, 'progress', 'Wrote abstract')]);
  const [first, second] = actions(await f.collect());
  const original = globalThis.fetch;
  let writes = 0;
  const intercepted = t.mock.method(globalThis, 'fetch', async (url, init) => {
    const request = JSON.parse(init.body);
    const response = await original(url, init);
    if (request.params.name === 'manage_note' && ++writes === 2) {
      await response.json();
      throw new Error('Simulated loss after server acceptance');
    }
    return response;
  });
  await assert.rejects(withLedger(f.options.ledgerPath,
    (ledger, save) => commitPush(f.config, f.options, ledger, save, {}, true)), failCode('UNREACHABLE'));
  intercepted.mock.restore();
  const ledger = f.ledger();
  assert.ok(ledger.committedKeys[first.dedupeKey]);
  assert.ok(ledger.pendingKeys[second.dedupeKey]);
  assert.equal((await f.bridge(['status'])).pendingCount, 1);
  assert.equal(ledger.lastSyncedRev, f.doc.rev);
  assert.equal((await f.card(f.cardId)).notes.length, 3);
  await f.write('write_task', { action: 'update', taskId: f.taskId, title: 'Human edit',
    readToken: (await f.card(f.cardId)).meta.readToken });
  assert.deepEqual(actions(await f.collect()), [second]);
  const replay = await f.bridge(['push', 'commit', '--all-safe']);
  assert.equal(replay.committed, 1);
  assert.equal(replay.lastSyncedRev, doc.rev);
  assert.equal((await f.bridge(['status'])).pendingCount, 0);
  assert.equal((await f.card(f.cardId)).notes.length, 3);
  assert.equal(Object.keys(f.ledger().committedKeys).length, 2);
});

test('advisory ledger lock excludes a concurrent writer and releases after success or failure', async t => {
  const f = await morning(t);
  const path = f.options.ledgerPath;
  const before = raw(path);
  await withLedger(path, async () => {
    const owner = readJSON(path + '.lock');
    assert.equal(owner.pid, process.pid);
    assert.equal(new Date(owner.createdAt).toISOString(), owner.createdAt);
    const result = await f.bridge(['pull', 'apply', '--from-focus'], undefined, 1);
    assert.equal(result.errorCode, 'LEDGER_LOCKED');
    assert.deepEqual(readJSON(path + '.lock'), owner);
  });
  assert.ok(raw(path) === before);
  assert.equal(f.today().rev, f.doc.rev);
  await assert.rejects(withLedger(path, () => { throw new Error('intentional'); }), /intentional/);
  assert.ok(!existsSync(path + '.lock'));
  await withLedger(path, () => unlinkSync(path + '.lock'));
  assert.equal((await f.pull()).pullGen, 2);
  assert.deepEqual(readdirSync(dirname(path)), ['ledger.json']);
});

test('malformed ledger fails closed without changing today or clobbering the original file', async t => {
  const f = await morning(t);
  for (const invalid of [{ version: 1 }, { ...f.ledger(), pullGen: -1 }]) {
    put(f.options.ledgerPath, invalid);
    const result = await f.bridge(['pull', 'apply', '--from-focus'], undefined, 1);
    assert.equal(result.errorCode, 'INVALID_LEDGER');
    assert.equal(f.today().rev, f.doc.rev);
    assert.deepEqual(readJSON(f.options.ledgerPath), invalid);
    assert.ok(!existsSync(f.options.ledgerPath + '.lock'));
  }
});

test('a committed check cannot hide a renamed heading or reverted agent context after baseline advancement', async t => {
  const f = await morning(t);
  const heading = f.doc.blocks[0];
  const doc = f.patch(f.doc, [tick(f.id), edit(f.ctx, '补充说明'), {
    op: 'replace_block', block_id: heading.id, block: { type: 'heading', text: '私人的日程' },
  }]);
  const result = await f.bridge(['push', 'commit', '--all-safe']);
  assert.equal(result.lastSyncedRev, doc.rev);
  const inspect = await f.bridge(['pull', 'inspect']);
  assert.equal(inspect.canAutoReplace, false);
  assert.equal(inspect.reason, 'LOCAL_EDITS_PRESENT');
  assert.deepEqual((await f.collect()).unmappedItems.map(item => item.text), ['私人的日程']);
  f.patch(doc, [edit(f.ctx, f.doc.blocks.find(b => b.id === f.ctx).text)]);
  assert.equal(actions(await f.collect()).length, 0);
});

test('an intervening Sagnex task edit needs an explicitly reviewed revision before the first note', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [tick(f.id)]);
  const [item] = actions(await f.collect());
  await f.write('write_task', { action: 'update', taskId: f.taskId, title: 'Updated by a human',
    readToken: (await f.card(f.cardId)).meta.readToken });
  const conflict = await f.bridge(['push', 'commit', '--all-safe'], undefined, 1);
  assert.equal(conflict.errorCode, 'CONFLICT_REV');
  assert.equal(conflict.httpStatus, 409);
  assert.equal(conflict.nextAction, 'reread_and_review');
  assert.equal((await f.bridge(['status'])).pendingCount, 0);
  const reviewed = await f.card(f.cardId);
  assert.equal(reviewed.notes.length, 1);
  const current = reviewed.streams[0].tasks[0];
  const result = await f.bridge(['push', 'commit'], {
    actions: [{ ...item, expectedRev: current.rev }], advanceTodayRev: doc.rev,
  });
  assert.equal(result.committed, 1);
  assert.equal((await f.card(f.cardId)).streams[0].tasks[0].title, 'Updated by a human');
});

for (const errorCode of ['CONFLICT_REV', 'ARCHIVED_READONLY']) {
  test('a real ' + errorCode + ' between get_card and manage_note clears the pending key', async t => {
    const f = await morning(t);
    f.patch(f.doc, [tick(f.id)]);
    const original = globalThis.fetch;
    let changed = false;
    t.mock.method(globalThis, 'fetch', async (url, init) => {
      if (!changed && JSON.parse(init.body).params.name === 'manage_note') {
        changed = true;
        const { readToken } = (await f.card(f.cardId)).meta;
        if (errorCode === 'ARCHIVED_READONLY') {
          await f.write('manage_card', { action: 'archive', cardId: f.cardId, readToken });
        } else {
          await f.write('write_task', { action: 'update', taskId: f.taskId, title: 'Human', readToken });
        }
      }
      return original(url, init);
    });
    await assert.rejects(withLedger(f.options.ledgerPath,
      (ledger, save) => commitPush(f.config, f.options, ledger, save, {}, true)), { errorCode, httpStatus: 409 });
    assert.ok(changed);
    assert.deepEqual(f.ledger().pendingKeys, {});
    assert.equal(f.ledger().lastSyncedRev, f.doc.rev);
    assert.equal((await f.card(f.cardId)).notes.length, 1);
  });
}

test('an edited block cannot replace a lost request, but the original reviewed action can recover its receipt', async t => {
  const f = await morning(t);
  const doc = f.patch(f.doc, [insert(f.ctx, 'original', 'First progress')]);
  const input = { actions: actions(await f.collect()), advanceTodayRev: doc.rev };
  const original = globalThis.fetch;
  const intercepted = t.mock.method(globalThis, 'fetch', async (url, init) => {
    const response = await original(url, init);
    if (JSON.parse(init.body).params.name === 'manage_note') {
      await response.json();
      throw new Error('lost after acceptance');
    }
    return response;
  });
  await assert.rejects(withLedger(f.options.ledgerPath,
    (ledger, save) => commitPush(f.config, f.options, ledger, save, input)), failCode('UNREACHABLE'));
  intercepted.mock.restore();
  f.patch(doc, [edit('original', 'Second progress')]);
  const blocked = await f.bridge(['push', 'commit', '--all-safe'], undefined, 1);
  assert.equal(blocked.errorCode, 'PENDING_REQUEST_CHANGED');
  const retried = await f.bridge(['push', 'commit'], input);
  assert.equal(retried.committed, 1);
  assert.equal(retried.advanced, false);
  const card = await f.card(f.cardId);
  assert.equal(card.notes.length, 2);
  assert.equal(card.notes.filter(n => n.content === 'First progress').length, 1);
  assert.deepEqual(actions(await f.collect()).map(a => a.content), ['Second progress']);
});

test('the skill frontmatter, connection snippets and discovery names agree with the compiled server', async t => {
  const guide = raw(join(root, 'SKILL.md')).replaceAll('\r\n', '\n');
  assert.match(guide, /^---\nname: sagnex-v3\ndescription: [^<>\n]{1,1024}\n---\n/);
  const tick = String.fromCharCode(96);
  const fence = tick.repeat(3);
  const configs = guide.split(fence + 'json\n').slice(1).map(text =>
    JSON.parse(text.split(fence)[0]).mcpServers['sagnex-v3']);
  assert.equal(configs.length, 2);
  assert.equal(configs[0].serverUrl, 'http://127.0.0.1:4317/mcp');
  assert.equal(configs[1].type, 'http');
  assert.equal(configs[1].url, configs[0].serverUrl);
  assert.ok(configs[1].headers.Authorization.includes('SAGNEX_V3_TOKEN'));
  assert.ok(guide.includes('bearer_token_env_var = "SAGNEX_V3_TOKEN"'));
  const f = await fixture(t);
  const { tools } = await rpc(f.config, 'tools/list');
  const { resources } = await rpc(f.config, 'resources/list');
  const { resourceTemplates } = await rpc(f.config, 'resources/templates/list');
  const { prompts } = await rpc(f.config, 'prompts/list');
  for (const item of [...tools, ...resources, ...resourceTemplates, ...prompts]) {
    const name = item.uriTemplate ?? item.uri ?? item.name;
    assert.ok(guide.includes(tick + name + tick), name);
  }
});
