#!/usr/bin/env node
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

function getLedgerPath() {
  if (process.env.SAGNEX_SLIP_LEDGER_PATH) {
    return process.env.SAGNEX_SLIP_LEDGER_PATH;
  }
  const base = process.env.LOCALAPPDATA || path.join(os.homedir(), '.local', 'share');
  return path.join(base, 'SagnexSlipBridge', 'ledger.json');
}

function defaultLedger() {
  return {
    schemaVersion: 1,
    notes: {
      today: {
        lastSyncedRev: 0,
        lastPulledAt: null,
        blockBindings: {},
        committedKeys: {},
      },
    },
  };
}

function loadLedger() {
  const file = getLedgerPath();
  if (!fs.existsSync(file)) return defaultLedger();
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  } catch {
    return defaultLedger();
  }
}

function saveLedger(ledger) {
  const file = getLedgerPath();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = `${file}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmp, JSON.stringify(ledger, null, 2), 'utf8');
  fs.renameSync(tmp, file);
}

function ensureNoteState(ledger, noteId) {
  if (!ledger.notes) ledger.notes = {};
  if (!ledger.notes[noteId]) {
    ledger.notes[noteId] = {
      lastSyncedRev: 0,
      lastPulledAt: null,
      blockBindings: {},
      committedKeys: {},
    };
  }
  return ledger.notes[noteId];
}

function sha16(str) {
  return crypto.createHash('sha256').update(str, 'utf8').digest('hex').slice(0, 16);
}

function readJsonInput(filePath) {
  const raw = filePath ? fs.readFileSync(filePath, 'utf8') : fs.readFileSync(0, 'utf8');
  return JSON.parse(raw.replace(/^\uFEFF/, ''));
}

function getFlag(args, name) {
  const idx = args.indexOf(name);
  return idx >= 0 ? args[idx + 1] : undefined;
}

const args = process.argv.slice(2);
const cmd = args[0] || 'status';

if (cmd === 'status') {
  const ledger = loadLedger();
  const noteId = getFlag(args, '--note-id') || 'today';
  const ns = ensureNoteState(ledger, noteId);
  console.log(
    JSON.stringify(
      {
        ledgerPath: getLedgerPath(),
        noteId,
        lastSyncedRev: ns.lastSyncedRev,
        lastPulledAt: ns.lastPulledAt,
        bindingCount: Object.keys(ns.blockBindings).length,
        committedCount: Object.keys(ns.committedKeys).length,
        blockBindings: ns.blockBindings,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

if (cmd === 'record-pull') {
  const noteId = getFlag(args, '--note-id') || 'today';
  const rev = Number(getFlag(args, '--rev'));
  if (!Number.isInteger(rev) || rev < 1) {
    console.error('record-pull requires valid --rev <n>');
    process.exit(1);
  }
  const inputFile = getFlag(args, '--input-file');
  const payload = readJsonInput(inputFile);
  // payload.bindings: Array<{ blockId, sagnexEventId, sagnexEventTitle, sagnexTaskId, sagnexTaskTitle }>
  const ledger = loadLedger();
  const ns = ensureNoteState(ledger, noteId);
  ns.lastSyncedRev = rev;
  ns.lastPulledAt = new Date().toISOString();
  if (payload.replaceBindings) {
    ns.blockBindings = {};
  }
  for (const b of payload.bindings || []) {
    if (!b.blockId) continue;
    ns.blockBindings[b.blockId] = {
      sagnexEventId: b.sagnexEventId ?? null,
      sagnexEventTitle: b.sagnexEventTitle ?? null,
      sagnexTaskId: b.sagnexTaskId ?? null,
      sagnexTaskTitle: b.sagnexTaskTitle ?? null,
      boundAt: new Date().toISOString(),
    };
  }
  saveLedger(ledger);
  console.log(
    JSON.stringify(
      {
        ok: true,
        noteId,
        lastSyncedRev: ns.lastSyncedRev,
        bindingCount: Object.keys(ns.blockBindings).length,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

if (cmd === 'match-diff') {
  const noteId = getFlag(args, '--note-id') || 'today';
  const inputFile = getFlag(args, '--input-file');
  const diff = readJsonInput(inputFile);
  const ledger = loadLedger();
  const ns = ensureNoteState(ledger, noteId);
  const bindings = ns.blockBindings || {};
  const committed = ns.committedKeys || {};

  const checkedMapped = [];
  const indentedNotesMapped = [];
  const unmappedItems = [];

  for (const c of diff.checkedChanged || []) {
    const binding = bindings[c.blockId] || (c.parentId ? bindings[c.parentId] : null);
    const dedupeKey = sha16(`check:${c.blockId}:${c.after}:${c.text}`);
    if (committed[dedupeKey]) continue;
    if (binding) {
      checkedMapped.push({ dedupeKey, ...c, binding });
    } else {
      unmappedItems.push({ kind: 'checked', dedupeKey, ...c });
    }
  }

  for (const a of diff.added || []) {
    const text = (a.text || '').trim();
    if (!text) continue;
    const binding = bindings[a.id] || (a.parentId ? bindings[a.parentId] : null);
    const dedupeKey = sha16(`add:${a.id}:${a.parentId || ''}:${text}`);
    if (committed[dedupeKey]) continue;
    if (binding && a.indent === 1 && a.type === 'text') {
      indentedNotesMapped.push({ dedupeKey, blockId: a.id, parentId: a.parentId, text, binding });
    } else {
      unmappedItems.push({ kind: 'added', dedupeKey, blockId: a.id, type: a.type, text });
    }
  }

  for (const u of diff.updated || []) {
    const text = (u.afterText || '').trim();
    const parentChanged = (u.beforeParentId || null) !== (u.afterParentId || u.parentId || null);
    const typeChanged = u.beforeType && u.afterType && u.beforeType !== u.afterType;
    if (!text) continue;
    if (text === (u.beforeText || '').trim() && !parentChanged && !typeChanged) continue;
    const targetParent = u.afterParentId ?? u.parentId ?? null;
    const binding = bindings[u.blockId] || (targetParent ? bindings[targetParent] : null);
    const dedupeKey = sha16(`upd:${u.blockId}:${targetParent || ''}:${text}`);
    if (committed[dedupeKey]) continue;
    const isTextNote = !u.afterType || u.afterType === 'text';
    if (binding && u.afterIndent === 1 && isTextNote) {
      indentedNotesMapped.push({
        dedupeKey,
        blockId: u.blockId,
        parentId: targetParent,
        beforeParentId: u.beforeParentId ?? null,
        text,
        beforeText: u.beforeText,
        binding,
      });
    } else if (!binding) {
      unmappedItems.push({ kind: 'updated', dedupeKey, blockId: u.blockId, text });
    }
  }

  console.log(
    JSON.stringify(
      {
        noteId,
        fromRev: diff.fromRev,
        toRev: diff.toRev,
        checkedMapped,
        indentedNotesMapped,
        unmappedItems,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

if (cmd === 'mark-synced') {
  const noteId = getFlag(args, '--note-id') || 'today';
  const rev = Number(getFlag(args, '--rev'));
  if (!Number.isInteger(rev) || rev < 1) {
    console.error('mark-synced requires valid --rev <n>');
    process.exit(1);
  }
  const inputFile = getFlag(args, '--input-file');
  const payload = inputFile ? readJsonInput(inputFile) : { committed: [] };
  const ledger = loadLedger();
  const ns = ensureNoteState(ledger, noteId);
  ns.lastSyncedRev = Math.max(ns.lastSyncedRev || 0, rev);
  for (const item of payload.committed || []) {
    if (!item.dedupeKey) continue;
    ns.committedKeys[item.dedupeKey] = {
      sagnexTaskId: item.sagnexTaskId ?? null,
      action: item.action ?? 'comment',
      syncedAt: new Date().toISOString(),
    };
  }
  saveLedger(ledger);
  console.log(
    JSON.stringify(
      {
        ok: true,
        noteId,
        lastSyncedRev: ns.lastSyncedRev,
        committedCount: Object.keys(ns.committedKeys).length,
      },
      null,
      2,
    ),
  );
  process.exit(0);
}

console.error(`Unknown command: ${cmd}`);
process.exit(1);
