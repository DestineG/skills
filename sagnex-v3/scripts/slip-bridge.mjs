import { spawnSync } from 'node:child_process';
import { createHash, randomUUID } from 'node:crypto';
import { unlinkSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import {
  atomicJSON, callTool, check, ClientError, getFocus, inputJSON, isObject,
  parseJSON, readJSON, runCLI, writePrivate,
} from './sagnex-v3.mjs';

const digest = (...parts) => createHash('sha256').update(JSON.stringify(parts)).digest('hex');
const entries = object => Object.keys(object).length;
const nonempty = value => typeof value === 'string' && value.trim().length > 0;
const validRev = rev => Number.isSafeInteger(rev) && rev > 0;

export function bridgeOptions(flags = {}, env = process.env, home = homedir()) {
  const dir = env.LOCALAPPDATA ? join(env.LOCALAPPDATA, 'SagnexV3SlipBridge')
    : join(home, '.local', 'share', 'sagnex-v3-slip-bridge');
  return {
    ledgerPath: resolve(flags['ledger-path'] || env.SAGNEX_V3_SLIP_LEDGER || join(dir, 'ledger.json')),
    slipCLI: flags['slip-cli'] || env.SAGNEX_SLIP_CLI_PATH || 'D:\\Projects\\tools\\Slip\\target\\release\\slip.exe',
    dataDir: flags['slip-data-dir'] || env.SAGNEX_SLIP_DATA_DIR,
  };
}

export function readLedger(path) {
  const ledger = readJSON(path, {
    version: 1, lastSyncedRev: null, baselineHash: null, baselineBlocks: [],
    blockBindings: {}, seededBlockIds: [], pullGen: 0, committedKeys: {}, ackedKeys: {}, pendingKeys: {},
  });
  check(ledger?.version === 1 && Number.isSafeInteger(ledger.pullGen) && ledger.pullGen >= 0 &&
    [ledger.blockBindings, ledger.committedKeys, ledger.ackedKeys, ledger.pendingKeys].every(isObject) &&
    Array.isArray(ledger.baselineBlocks) && Array.isArray(ledger.seededBlockIds) &&
    (ledger.lastSyncedRev === null ? ledger.pullGen === 0 :
      validRev(ledger.lastSyncedRev) && nonempty(ledger.baselineHash)), 'INVALID_LEDGER');
  return ledger;
}

export function status(ledger) {
  return {
    lastSyncedRev: ledger.lastSyncedRev, bindingCount: entries(ledger.blockBindings),
    pullGen: ledger.pullGen, pendingCount: entries(ledger.pendingKeys), ackedCount: entries(ledger.ackedKeys),
  };
}

export async function withLedger(path, fn) {
  const lock = path + '.lock';
  try { writePrivate(lock, { pid: process.pid, createdAt: new Date().toISOString() }); }
  catch (error) { throw new ClientError(error.code === 'EEXIST' ? 'LEDGER_LOCKED' : 'LEDGER_IO_ERROR'); }
  try {
    const ledger = readLedger(path);
    return await fn(ledger, () => atomicJSON(path, ledger));
  } finally {
    try { unlinkSync(lock); } catch (error) { if (error.code !== 'ENOENT') throw error; }
  }
}

export function runSlip(options, args, payload) {
  const { slipCLI, dataDir, ledgerPath } = options;
  const argv = dataDir ? ['--data-dir', dataDir, ...args] : [...args];
  const input = payload && join(dirname(ledgerPath), '.slip-' + randomUUID() + '.json');
  try {
    if (input) {
      writePrivate(input, payload);
      argv.push('--input-file', input);
    }
    // Do not forward Sagnex credentials to the subprocess.
    const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^SAGNEX_/i.test(key)));
    const { status, error, stdout, stderr } = spawnSync(slipCLI, argv, {
      shell: false, windowsHide: true, encoding: 'utf8', timeout: 15000, env, maxBuffer: 16 * 1024 * 1024,
    });
    check(!error, 'SLIP_EXEC_FAILED');
    if (status !== 0) {
      let code;
      try { code = JSON.parse(stderr).error.code; } catch { /* Never reflect Slip diagnostics. */ }
      const known = ['NOT_FOUND', 'SNAPSHOT_EXPIRED', 'CONFLICT', 'INVALID_DOCUMENT',
        'IO_ERROR', 'IDEMPOTENCY_MISMATCH', 'LIMIT_EXCEEDED'];
      throw new ClientError(known.includes(code) ? code : 'SLIP_FAILED');
    }
    return parseJSON(stdout, 'INVALID_SLIP_RESPONSE');
  } finally {
    if (input) {
      try { unlinkSync(input); } catch (error) { if (error.code !== 'ENOENT') throw error; }
    }
  }
}

const paperMarkers = /[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{32}|#\d+|!(?:done|local|sync)|[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/giu;
const secretPatterns = [
  /\bbearer\s+\S+|-----BEGIN [^-]*PRIVATE KEY/i,
  /(?:api[-_ ]?key|access[-_ ]?key|secret(?:[-_ ]?key)?|pass(?:word|wd|phrase)|pwd|token|authorization|密码|密钥|令牌)["']?\s*[:=：]\s*\S/i,
  /(?:\bsk-|gh[pousr]_|github_pat_|glpat-|xox[baprs]-|AIza)[\w-]{4,}/i,
  /(?:AKIA|ASIA)[0-9A-Z]{16}/,
  /eyJ[\w-]+\.[\w-]+\.[\w-]+|[a-z][\w+.-]*:\/\/[^\s/]+:[^\s/]+@/i,
];

export function isSensitive(text, token) {
  if (typeof text !== 'string') return false;
  const normalized = text.normalize('NFKC').replace(/\p{Cf}/gu, '');
  return Boolean(token && (text.includes(token) || normalized.includes(token))) ||
    secretPatterns.some(pattern => pattern.test(normalized));
}

export function cleanPaper(text, token) {
  if (!nonempty(text) || isSensitive(text, token)) return '';
  const clean = text.replace(paperMarkers, ' ').replace(/\s+/g, ' ').trim();
  return isSensitive(clean, token) ? '' : clean;
}

function cleanField(text, token) {
  return typeof text === 'string' && !isSensitive(text, token) && text.replace(paperMarkers, '') === text;
}

export function buildPlan(view, token) {
  const blocks = [];
  const bindings = {};
  const cards = new Set();
  const tasks = new Set();
  const heading = (id, text) => blocks.push({ id, type: 'heading', text });
  function section(list, limit, id, name) {
    let count = 0;
    for (const card of list) {
      const task = card.focusTask;
      if (!task || tasks.has(task.id) || cards.has(card.id)) continue;
      const title = cleanPaper(task.title, token);
      const label = cleanPaper(card.title, token);
      if (!title || isSensitive(card.title, token)) continue;
      const combined = label && label !== title ? label + ' · ' + title : title;
      if (isSensitive(combined, token)) continue;
      if (count === 0 && id !== 'h_today') heading(id, name);
      const blockId = 'b_' + digest(card.id, task.id).slice(0, 12);
      blocks.push({ id: blockId, type: 'check', checked: false, text: combined });
      bindings[blockId] = { cardId: card.id, taskId: task.id, expectedRev: task.rev };
      const context = cleanPaper(task.latestNotePreview || task.statusDesc, token);
      if (context) blocks.push({ id: blockId + '_ctx', type: 'text', indent: 1, text: '上次进展：' + context });
      tasks.add(task.id);
      cards.add(card.id);
      if (++count === limit) break;
    }
  }
  heading('h_today', '今日推进');
  section(view.inProgressCards, 5, 'h_today', '今日推进');
  section(view.pausedCards, 3, 'h_paused', '顺手推进');
  let dueCount = 0;
  for (const item of view.upcomingDue) {
    if (tasks.has(item.id) || cards.has(item.cardId) || isSensitive(item.cardTitle, token)) continue;
    const title = cleanPaper(item.title, token);
    if (!title) continue;
    if (dueCount === 0) heading('h_due', '近期截止');
    const id = 'b_' + digest(item.kind, item.id).slice(0, 12);
    const label = cleanPaper(item.label, token);
    const text = label ? title + '（' + label + '）' : title;
    if (item.kind === 'task') {
      blocks.push({ id, type: 'check', checked: false, text });
      bindings[id] = { cardId: item.cardId, taskId: item.id };
      tasks.add(item.id);
    } else {
      blocks.push({ id, type: 'text', text });
    }
    cards.add(item.cardId);
    if (++dueCount === 2) break;
  }
  return { blocks, bindings };
}

export function validatePlan({ blocks, bindings }, token) {
  check(Array.isArray(blocks) && blocks.length && isObject(bindings), 'INVALID_PLAN');
  const seen = new Set();
  const checks = new Set();
  for (const block of blocks) {
    check(isObject(block) && Object.keys(block).every(k => ['type', 'text', 'checked', 'indent', 'id'].includes(k)),
      'INVALID_BLOCK');
    const { id, text = '', type, checked = false, indent = 0 } = block;
    check(cleanField(text, token) && cleanField(id, token), 'UNCLEAN_PAPER');
    check(/^[\w-]+$/.test(id) && !seen.has(id) && !Object.hasOwn(Object.prototype, id) &&
      ['check', 'heading', 'text', 'divider'].includes(type) &&
      [0, 1].includes(indent) && (indent === 0 || ['check', 'text'].includes(type)) &&
      typeof checked === 'boolean' && (!checked || type === 'check'), 'INVALID_BLOCK');
    seen.add(id);
    if (type === 'check' && !indent) checks.add(id);
  }
  const validated = {};
  for (const [id, target] of Object.entries(bindings)) {
    check(checks.has(id) && nonempty(target?.taskId) && nonempty(target.cardId) &&
      !isSensitive(target.taskId, token) && !isSensitive(target.cardId, token), 'INVALID_BINDING');
    check(target.expectedRev === undefined || validRev(target.expectedRev), 'INVALID_BINDING');
    validated[id] = { cardId: target.cardId, taskId: target.taskId, expectedRev: target.expectedRev };
  }
  return validated;
}

// read supplies the CAS + full ordered parent graph. diff supplies the edit set.
// If a snapshot is gone, the private baseline still permits the same comparison.
function readChanges(options, ledger, noteId) {
  const since = noteId === 'today' ? ledger.lastSyncedRev : null;
  const read = () => {
    const doc = runSlip(options, ['read', noteId]);
    check(doc?.id === noteId && typeof doc.archived === 'boolean' && validRev(doc.rev) && nonempty(doc.casToken) &&
      nonempty(doc.contentHash) && Array.isArray(doc.blocks), 'INVALID_SLIP_RESPONSE');
    return doc;
  };
  let doc = read();
  const drift = () => since !== null &&
    (doc.rev < since || (since === doc.rev && ledger.baselineHash !== doc.contentHash));
  if (drift()) return { doc, drift: true };
  // Scratch has no mapped progress. Archived notes need no edit history either.
  if (noteId === 'scratch' || doc.archived) return { doc, drift: false };
  let diff;
  try {
    diff = runSlip(options, ['diff', noteId, '--since-rev', String(since ?? 1)]);
    check(diff.toRev === doc.rev && diff.noteId === noteId, 'SLIP_CHANGED_DURING_READ');
  } catch (error) {
    if (error.errorCode !== 'SNAPSHOT_EXPIRED') throw error;
    doc = read();
  }
  return { doc, diff, drift: drift() };
}

function binding(ledger, id) {
  return Object.hasOwn(ledger.blockBindings, id) ? ledger.blockBindings[id] : null;
}

// Unlike the sync baseline, the seed stays fixed until the next pull. A note
// receipt must not turn layout changes or a renamed check into agent content.
function layoutHash(doc, ledger) {
  const seeds = new Set(ledger.seededBlockIds);
  return digest(doc.title, doc.color, doc.archived, doc.blocks.filter(b => seeds.has(b.id)).map(b => {
    const context = b.type === 'text' && b.indent === 1 && binding(ledger, b.parentId);
    return [b.id, b.type, b.indent, b.parentId, context && nonempty(b.text) ? null : b.text,
      binding(ledger, b.id) ? null : b.checked];
  }));
}

function buckets() {
  return { checkedMapped: [], indentedNotesMapped: [], unmappedItems: [], sensitiveSkipped: [] };
}

export function classify({ doc, diff }, ledger, token, out = buckets()) {
  const noteId = doc.id;
  const today = noteId === 'today';
  const before = new Map(today ? ledger.baselineBlocks.map(b => [b.id, b]) : []);
  const checks = new Set(doc.blocks.filter(b => b.type === 'check' && !b.indent).map(b => b.id));
  const ticks = new Set(diff?.checkedChanged.filter(c => c.after && !c.before).map(c => c.blockId));
  const edits = new Set(diff?.updated.map(c => c.blockId));
  for (const block of doc.blocks) {
    const { id: blockId, text, type, indent, checked, parentId } = block;
    if (isSensitive(text, token) || isSensitive(blockId, token)) {
      out.sensitiveSkipped.push({ noteId, blockId: isSensitive(blockId, token) ? '[REDACTED]' : blockId,
        reason: 'SENSITIVE_TEXT' });
      continue;
    }
    if (!nonempty(text) || type === 'divider') continue;
    const old = before.get(blockId);
    const unchangedSeed = today && ledger.seedHashes?.[blockId] === digest(type, text);
    const self = today && checks.has(blockId) && binding(ledger, blockId);
    const parent = today && indent === 1 && type === 'text' && checks.has(parentId) && binding(ledger, parentId);
    const target = self || parent;
    if (target) {
      if (self) {
        if (!checked || (old?.checked && !ticks.has(blockId))) continue;
      } else if (unchangedSeed || (old?.type === type && old.text === text &&
        old.parentId === parentId && !edits.has(blockId))) {
        continue;
      }
      const content = self ? '今日已推进：' + text.trim() : text.trim();
      const dedupeKey = digest(noteId, ledger.pullGen, blockId, target.cardId, target.taskId,
        self ? 'checked' : 'note', content);
      if (ledger.committedKeys[dedupeKey]) continue;
      const item = { noteId, blockId, dedupeKey, ...target, content, recommendedAction: 'add_note',
        neverAutoComplete: true };
      (self ? out.checkedMapped : out.indentedNotesMapped).push(item);
    } else {
      if (unchangedSeed) continue;
      const dedupeKey = digest(noteId, blockId, type, text, checked, parentId);
      if (!ledger.ackedKeys[dedupeKey] && !ledger.committedKeys[dedupeKey]) {
        out.unmappedItems.push({ noteId, blockId, dedupeKey, type, text, checked });
      }
    }
  }
  return out;
}

const mapped = result => [...result.checkedMapped, ...result.indentedNotesMapped];

export function collect(options, ledger, token) {
  const today = readChanges(options, ledger, 'today');
  check(!today.drift, 'BASELINE_HASH_DRIFT');
  check(!today.doc.archived, 'TODAY_ARCHIVED');
  const out = classify(today, ledger, token);
  try {
    const scratch = readChanges(options, ledger, 'scratch');
    if (!scratch.doc.archived) classify(scratch, ledger, token, out);
  } catch (error) {
    if (error.errorCode !== 'NOT_FOUND') throw error;
  }
  return { todayRev: today.doc.rev, ...out };
}

function guard(changes, ledger, token) {
  const { doc, drift } = changes;
  if (drift) return 'BASELINE_HASH_DRIFT';
  if (doc.archived) return 'TODAY_ARCHIVED';
  const result = classify(changes, ledger, token);
  if (entries(ledger.pendingKeys) || mapped(result).length) return 'PENDING_UNSYNCED_PROGRESS';
  const changed = ledger.lastSyncedRev === null
    ? doc.rev !== 1 || doc.blocks.some(b => b.type !== 'text' || b.text.trim())
    : doc.rev !== ledger.lastSyncedRev;
  if (changed || result.unmappedItems.length || result.sensitiveSkipped.length ||
    (ledger.layoutHash && ledger.layoutHash !== layoutHash(doc, ledger))) return 'LOCAL_EDITS_PRESENT';
  return null;
}

export async function inspectPull(config, options, ledger) {
  const { view } = await getFocus(config, { includeNotes: 1 });
  const changes = readChanges(options, ledger, 'today');
  const reason = guard(changes, ledger, config.token);
  return {
    canAutoReplace: !reason, reason, expectedRev: changes.doc.rev, expectedToken: changes.doc.casToken,
    plan: buildPlan(view, config.token),
  };
}

function baseline(ledger, doc, token) {
  ledger.lastSyncedRev = doc.rev;
  ledger.baselineHash = doc.contentHash;
  // A secret typed by a human must never be copied into the bridge's state.
  ledger.baselineBlocks = doc.blocks.filter(b => !isSensitive(b.id, token)).map(block => ({
    ...block,
    text: isSensitive(block.text, token) ? null : block.text,
    parentId: isSensitive(block.parentId, token) ? null : block.parentId,
  }));
}

export function applyPull(config, options, ledger, save, input, force = false) {
  const changes = readChanges(options, ledger, 'today');
  check(!changes.drift, 'BASELINE_HASH_DRIFT');
  check(!changes.doc.archived, 'TODAY_ARCHIVED');
  const { expectedRev, expectedToken, blocks } = input;
  check(expectedRev === changes.doc.rev && expectedToken === changes.doc.casToken, 'STALE_CAS');
  const bindings = validatePlan(input, config.token);
  const reason = guard(changes, ledger, config.token);
  check(!reason || (force && !entries(ledger.pendingKeys)), reason);
  const doc = runSlip(options, ['replace'], { noteId: 'today', expectedRev, expectedToken, blocks });
  check(doc.id === 'today' && doc.rev === expectedRev + 1 && nonempty(doc.contentHash), 'INVALID_SLIP_RESPONSE');
  baseline(ledger, doc, config.token);
  ledger.blockBindings = bindings;
  ledger.seededBlockIds = doc.blocks.map(block => block.id);
  ledger.seedHashes = Object.fromEntries(doc.blocks.map(b => [b.id, digest(b.type, b.text)]));
  ledger.layoutHash = layoutHash(doc, ledger);
  ledger.pullGen++;
  save();
  return { ok: true, ...status(ledger), baselineHash: ledger.baselineHash };
}

const sameItem = (a, b) => a.noteId === b.noteId && a.blockId === b.blockId;
const sameTarget = (a, b) => sameItem(a, b) && a.cardId === b.cardId && a.taskId === b.taskId;

export function ackLocal(options, ledger, save, token, input) {
  check(Array.isArray(input.items));
  const items = collect(options, ledger, token).unmappedItems;
  const available = new Map(items.map(item => [item.dedupeKey, item]));
  let acknowledged = 0;
  for (const item of input.items) {
    check(isObject(item) && /^[a-f0-9]{64}$/.test(item.dedupeKey), 'INVALID_ACK');
    const { noteId, blockId, dedupeKey } = item;
    const current = ledger.ackedKeys[dedupeKey] || available.get(dedupeKey);
    check(current && sameItem(current, item), 'INVALID_ACK');
    if (!ledger.ackedKeys[dedupeKey]) {
      ledger.ackedKeys[dedupeKey] = { noteId, blockId };
      acknowledged++;
    }
  }
  if (acknowledged) save();
  return { ok: true, acknowledged, ackedCount: entries(ledger.ackedKeys) };
}

function validateActions(actions, fresh, ledger, token) {
  check(Array.isArray(actions));
  const available = new Map(mapped(fresh).map(item => [item.dedupeKey, item]));
  const queue = new Map();
  for (const item of actions) {
    check(isObject(item) && nonempty(item.content) && /^[a-f0-9]{64}$/.test(item.dedupeKey), 'INVALID_ACTION');
    const { dedupeKey, content } = item;
    check(!isSensitive(content, token), 'SENSITIVE_TEXT');
    const prior = ledger.committedKeys[dedupeKey] ?? queue.get(dedupeKey) ?? ledger.pendingKeys[dedupeKey];
    const contentHash = digest(content);
    if (prior) {
      check(sameTarget(prior, item) && prior.contentHash === contentHash, 'ACTION_KEY_REUSED');
      if (ledger.committedKeys[dedupeKey] || queue.has(dedupeKey)) continue;
      // A reviewed retry can outlive its original Slip text. It must still
      // match the frozen intent and a target in this pull's private bindings.
      check(Object.values(ledger.blockBindings).some(target =>
        target.cardId === prior.cardId && target.taskId === prior.taskId), 'TASK_BINDING_MISMATCH');
      queue.set(dedupeKey, { ...prior, dedupeKey, content });
      continue;
    }
    // The live classification resolves a child through its current bound parent.
    const actual = available.get(dedupeKey);
    check(actual && sameTarget(actual, item) && actual.content === content, 'UNBOUND_OR_STALE_ACTION');
    check(item.expectedRev === undefined || validRev(item.expectedRev), 'INVALID_REV');
    queue.set(dedupeKey, { ...actual, contentHash, expectedRev: item.expectedRev ?? actual.expectedRev });
  }
  return [...queue.values()];
}

const explicitRejections = new Set([
  'CONFLICT_REV', 'INVALID_INPUT', 'NOT_FOUND', 'KEY_REUSED', 'ARCHIVED_READONLY',
  'PERMISSION_DENIED', 'AUTH_REQUIRED', 'MCP_RPC_ERROR', 'MCP_TOOL_ERROR',
]);

async function commitOne(config, ledger, save, item) {
  const { noteId, blockId, cardId, taskId, content, dedupeKey, contentHash } = item;
  let intent = ledger.pendingKeys[dedupeKey];
  if (!intent) {
    const detail = await callTool(config, 'get_card', { cardId });
    const stream = detail.streams.find(s => s.tasks.some(t => t.id === taskId));
    const task = stream?.tasks.find(t => t.id === taskId);
    check(detail.card.id === cardId && validRev(task?.rev), 'TASK_BINDING_MISMATCH');
    check(!detail.card.archivedAt && !stream.archivedAt, 'ARCHIVED_READONLY', { httpStatus: 409, retryable: false });
    if (item.expectedRev !== undefined && task.rev !== item.expectedRev) {
      throw new ClientError('CONFLICT_REV', {
        httpStatus: 409, retryable: false, nextAction: 'reread_and_review',
        conflicts: [{ field: 'rev', before: item.expectedRev, current: task.rev, proposed: 'add_note' }],
      });
    }
    // The server journals the complete request, including its guard. Persist the exact
    // revision before sending so a crash after acceptance cannot change the retry.
    intent = { noteId, blockId, cardId, taskId, contentHash, expectedRev: task.rev };
    ledger.pendingKeys[dedupeKey] = intent;
    save();
  }
  const clientRequestId = 'slip-bridge-' + dedupeKey;
  let result;
  try {
    result = await callTool(config, 'manage_note', {
      action: 'create', targetType: 'task', targetId: taskId, content,
      clientRequestId, expectedRev: intent.expectedRev,
    });
  } catch (error) {
    // An explicit rejection has no outstanding write. Preserve the intent
    // across transport failures or ambiguous outcomes for an exact replay.
    if ((error.httpStatus ?? 0) < 500 && explicitRejections.has(error.errorCode)) {
      delete ledger.pendingKeys[dedupeKey];
      save();
    }
    throw error;
  }
  check(result.receipt?.status === 'applied' && nonempty(result.noteId), 'OUTCOME_UNKNOWN');
  ledger.committedKeys[dedupeKey] = {
    ...intent, clientRequestId, sagnexNoteId: result.noteId, operationIds: result.operationIds,
  };
  delete ledger.pendingKeys[dedupeKey];
  save();
}

export async function commitPush(config, options, ledger, save, input, allSafe = false) {
  const fresh = collect(options, ledger, config.token);
  const actions = allSafe ? mapped(fresh) : input.actions;
  const advanceTodayRev = allSafe ? fresh.todayRev : input.advanceTodayRev;
  check(advanceTodayRev === undefined || validRev(advanceTodayRev), 'INVALID_REV');
  const queue = validateActions(actions, fresh, ledger, config.token);
  if (allSafe) {
    const selected = new Set(queue.map(item => item.dedupeKey));
    check(Object.keys(ledger.pendingKeys).every(key => selected.has(key)),
      'PENDING_REQUEST_CHANGED', { nextAction: 'retry_original_actions' });
  }
  for (const item of queue) await commitOne(config, ledger, save, item);
  let advanced = false;
  if (advanceTodayRev !== undefined) {
    const changes = readChanges(options, ledger, 'today');
    check(!changes.drift, 'BASELINE_HASH_DRIFT');
    check(!changes.doc.archived, 'TODAY_ARCHIVED');
    if (changes.doc.rev === advanceTodayRev && !entries(ledger.pendingKeys) &&
      !mapped(classify(changes, ledger, config.token)).length) {
      baseline(ledger, changes.doc, config.token);
      save();
      advanced = true;
    }
  }
  return { ok: true, committed: queue.length, skipped: actions.length - queue.length,
    advanced, lastSyncedRev: ledger.lastSyncedRev };
}

export async function bridgeCommand(config, args, flags = {}) {
  const options = bridgeOptions(flags);
  const command = args.join(' ');
  const fromFocus = flags['from-focus'];
  check(!(fromFocus && flags.force), 'INVALID_FLAG');
  if (command === 'status') return status(readLedger(options.ledgerPath));
  check(['pull inspect', 'pull apply', 'push collect', 'push commit', 'push ack-local'].includes(command),
    'UNKNOWN_COMMAND');
  const allSafe = flags['all-safe'];
  check((!fromFocus && !flags.force || command === 'pull apply') &&
    (!allSafe || command === 'push commit'), 'INVALID_FLAG');
  const needsInput = command === 'push ack-local' || (command === 'push commit' && !allSafe) ||
    (command === 'pull apply' && !fromFocus);
  const input = needsInput ? await inputJSON() : {};
  check(isObject(input));
  return withLedger(options.ledgerPath, async (ledger, save) => {
    switch (command) {
      case 'pull inspect': return inspectPull(config, options, ledger);
      case 'pull apply': {
        if (fromFocus) {
          const { expectedRev, expectedToken, plan } = await inspectPull(config, options, ledger);
          return applyPull(config, options, ledger, save, { expectedRev, expectedToken, ...plan });
        }
        return applyPull(config, options, ledger, save, input, flags.force);
      }
      case 'push collect': return collect(options, ledger, config.token);
      case 'push commit': return commitPush(config, options, ledger, save, input, allSafe);
      case 'push ack-local': return ackLocal(options, ledger, save, config.token, input);
    }
  });
}

if (import.meta.main) {
  await runCLI(bridgeCommand, ['ledger-path', 'slip-cli', 'slip-data-dir'], ['force', 'from-focus', 'all-safe']);
}
