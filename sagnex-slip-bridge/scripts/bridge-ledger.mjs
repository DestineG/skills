#!/usr/bin/env node
import { matchDiff } from "./reconcile.mjs";
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import crypto from "node:crypto";
import { fileURLToPath } from "node:url";

export const file =
  process.env.SAGNEX_SLIP_LEDGER_PATH ||
  path.join(
    process.env.LOCALAPPDATA || path.join(os.homedir(), ".local", "share"),
    "SagnexSlipBridge",
    "ledger.json",
  );
export const now = () =>
  new Date(process.env.SAGNEX_NOW_ISO || Date.now()).toISOString();
export const sha16 = (s) =>
  crypto.createHash("sha256").update(s).digest("hex").slice(0, 16);
export const normalizeText = (s) => s.trim().replace(/\s+/gu, " ");
export const isUUID = (s) =>
  typeof s === "string" &&
  /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(s);
export const isSensitiveText = (s) =>
  /(?:密码|口令|私钥|密钥|授权码|验证码)(?:\s*[:：=是为]\s*|\s+)\S|[A-Za-z0-9_+/]{32,}|[A-Za-z0-9_+/-]{40,}|(?:\bsk-|gh[pousr]_|github_pat_|AKIA|ASIA[A-Z0-9]{16}|AIza|-----BEGIN\s|Bearer\s+|(?:password|passwd|secret|api[_-]?key|token)["']?\s*[:=])/i.test(
    s,
  );
export function check(ok, code = "INVALID_INPUT") {
  if (!ok) throw Error(code);
}
export function assertCleanSlipBlocks(blocks) {
  for (const { text } of blocks)
    check(
      !isSensitiveText(text) &&
        !/[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}|!(done|pause|local|start|sync|skip|archive)\b|#T?\d+|<!--\s*task\s*:/i.test(
          text,
        ),
      "DIRTY_PAPER",
    );
}
const map = (x) =>
  x && typeof x === "object" && Object.getPrototypeOf(x) === Object.prototype;
const safe = (k) =>
  typeof k === "string" && k.length > 0 && !(k in Object.prototype);
export function canonical(blocks) {
  const ids = new Set();
  return blocks.map(
    ({ id, type, indent = 0, checked = false, parentId = null, text = "" }) => {
      check(
        safe(id) &&
          !ids.has(id) &&
          ["heading", "check", "divider", "text"].includes(type) &&
          typeof text === "string" &&
          typeof checked === "boolean" &&
          [0, 1].includes(indent) &&
          (parentId === null || safe(parentId)),
        "INVALID_BLOCK",
      );
      ids.add(id);
      return { id, type, indent, checked, parentId, text };
    },
  );
}
function fresh() {
  return {
    lastSyncedRev: 0,
    lastPulledAt: null,
    lastSyncedAt: null,
    baselineHash: null,
    baselineBlocks: [],
    blockBindings: {},
    pendingIntents: {},
    committedKeys: {},
    proposedKeys: {},
    dismissedKeys: {},
    reviewedLocalKeys: {},
    inboxCommittedBlocks: {},
    pullGen: 0,
    replaceIntent: null,
  };
}
const nonempty = (s) => typeof s === "string" && !!s.trim();
const validBinding = (b) =>
  map(b) && isUUID(b.sagnexEventId) && isUUID(b.sagnexTaskId);
export function validDate(s) {
  if (typeof s !== "string" || !/^(?!0000)\d{4}-\d\d-\d\d$/.test(s))
    return false;
  const ms = Date.parse(s + "T00:00:00Z");
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === s;
}
function validTimestamp(s) {
  if (
    typeof s !== "string" ||
    !/^\d{4}-\d{2}-\d{2}T/.test(s) ||
    !Number.isFinite(Date.parse(s))
  )
    return false;
  const date = s.slice(0, 10);
  return new Date(date + "T00:00:00Z").toISOString().slice(0, 10) === date;
}
function validReceipt(v) {
  if (!validTimestamp(v.syncedAt)) return false;
  switch (v.action) {
    case "comment_note":
      return isUUID(v.sagnexTaskId) && nonempty(v.idempotencyKey);
    case "inbox_task_add":
      return nonempty(v.blockId) && nonempty(v.idempotencyKey);
    case "comment":
    case "done":
      return isUUID(v.sagnexTaskId);
    default:
      return false;
  }
}
function validate(l) {
  check([1, 2].includes(l.schemaVersion) && map(l.notes) && map(l.notes.today));
  if (l.schemaVersion === 1) {
    for (const n of Object.values(l.notes)) {
      check(
        map(n) &&
          map(n.blockBindings) &&
          map(n.committedKeys) &&
          Number.isSafeInteger(n.lastSyncedRev),
      );
      Object.assign(n, { ...fresh(), ...n });
      // A legacy key can suppress duplicates without authorizing a write or
      // fabricating a successful receipt for a missing task or timestamp.
      n.legacyCommentKeys = {};
      for (const [key, b] of Object.entries(n.blockBindings)) {
        if (!validBinding(b)) delete n.blockBindings[key];
      }
      for (const [key, r] of Object.entries(n.committedKeys)) {
        if (map(r) && r.action === "comment" && !validReceipt(r)) {
          check(safe(key));
          n.legacyCommentKeys[key] = true;
          delete n.committedKeys[key];
        }
      }
    }
    l.notes.scratch ??= fresh();
    l.schemaVersion = 2;
  }
  check(map(l.notes.scratch));
  for (const n of Object.values(l.notes)) {
    check(map(n));
    if (Object.hasOwn(n, "legacyCommentKeys"))
      check(
        map(n.legacyCommentKeys) &&
          Object.entries(n.legacyCommentKeys).every(
            ([k, v]) => safe(k) && v === true,
          ),
      );
    // Existing v2 files predate generation and block-level receipts.
    for (const k of [
      "pullGen",
      "replaceIntent",
      "reviewedLocalKeys",
      "inboxCommittedBlocks",
    ])
      if (!Object.hasOwn(n, k)) n[k] = fresh()[k];
    check(Number.isSafeInteger(n.pullGen) && n.pullGen >= 0);
    const r = n.replaceIntent;
    if (r !== null) {
      check(
        map(r) &&
          Number.isSafeInteger(r.expectedRev) &&
          r.expectedRev >= 0 &&
          safe(r.expectedToken) &&
          safe(r.requestId) &&
          safe(r.plannedBlocksHash) &&
          Array.isArray(r.plannedBindings),
      );
      canonical(r.blocks);
      check(sha16(JSON.stringify(r.blocks)) === r.plannedBlocksHash);
      assertCleanSlipBlocks(r.blocks);
      const ids = new Set(),
        tasks = new Set();
      check(
        r.expectedRev >= n.lastSyncedRev &&
          /^morning-pull-\d{4}-\d{2}-\d{2}-r\d+$/.test(r.requestId) &&
          validDate(r.requestId.slice(13, 23)) &&
          r.requestId.endsWith("-r" + r.expectedRev),
      );
      if ("asOfDate" in r)
        check(
          validDate(r.asOfDate) && r.plannedBindings.some((b) => b.dueDate),
        );
      if ("asOfDate" in r || "intentDigest" in r || "baselineDigest" in r)
        check(
          r.intentDigest === intentDigest(r) &&
            r.baselineDigest === baselineDigest(n),
        );

      for (const b of r.plannedBindings) {
        check(
          validBinding(b) &&
            !ids.has(b.blockId) &&
            !tasks.has(b.sagnexTaskId.toLowerCase()) &&
            r.blocks.some(
              (x) => x.id === b.blockId && x.type === "check" && !x.indent,
            ) &&
            [b.sagnexEventTitle, b.sagnexTaskTitle].every(
              (x) => nonempty(x) && !isSensitiveText(x),
            ),
        );
        if ("dueDate" in b)
          check(validDate(b.dueDate) && validDate(r.asOfDate));
        ids.add(b.blockId);
        tasks.add(b.sagnexTaskId.toLowerCase());
      }
    }
    check(
      Array.isArray(n.baselineBlocks) &&
        Number.isSafeInteger(n.lastSyncedRev) &&
        n.lastSyncedRev >= 0,
    );
    check(
      n.baselineHash === null ||
        (typeof n.baselineHash === "string" &&
          /^[a-f0-9]{16,64}$/i.test(n.baselineHash)),
    );
    for (const field of ["lastPulledAt", "lastSyncedAt"])
      check(n[field] === null || typeof n[field] === "string");
    for (const b of n.baselineBlocks)
      check(
        ["id", "type", "text", "checked", "indent", "parentId"].every((k) =>
          Object.hasOwn(b, k),
        ),
      );
    canonical(n.baselineBlocks);
    for (const field of [
      "blockBindings",
      "committedKeys",
      "pendingIntents",
      "proposedKeys",
      "dismissedKeys",
      "reviewedLocalKeys",
      "inboxCommittedBlocks",
    ]) {
      check(map(n[field]));
      for (const [k, v] of Object.entries(n[field])) {
        check(safe(k) && map(v));
        if (field === "reviewedLocalKeys")
          check(safe(v.blockId) && safe(v.fingerprint));
        if (field === "inboxCommittedBlocks")
          check(safe(v.dedupeKey) && safe(v.fingerprint));
        if (field === "blockBindings") check(validBinding(v));
        if (field === "proposedKeys")
          check(
            v.dedupeKey === k &&
              safe(v.blockId) &&
              safe(v.fingerprint) &&
              ["today", "scratch"].includes(v.noteId) &&
              safe(v.proposalId) &&
              ["pending", "accepted", "dismissed"].includes(v.status),
          );
        if (field === "pendingIntents")
          check(safe(v.idempotencyKey) && safe(v.digest) && safe(v.blockId));
        if (field === "committedKeys") check(validReceipt(v));
        if (field === "dismissedKeys") check(safe(v.proposalId));
      }
    }
  }
  const scratch = l.notes.scratch;
  for (const [dedupeKey, r] of Object.entries(scratch.committedKeys)) {
    if (r.action === "inbox_task_add" && safe(r.blockId) && safe(r.fingerprint))
      scratch.inboxCommittedBlocks[r.blockId] ??= {
        dedupeKey,
        fingerprint: r.fingerprint,
      };
  }
  return l;
}
export function loadLedger() {
  let raw;
  try {
    raw = fs.readFileSync(file, "utf8");
  } catch (e) {
    if (e.code === "ENOENT")
      return { schemaVersion: 2, notes: { today: fresh(), scratch: fresh() } };
    throw e;
  }
  try {
    return validate(JSON.parse(raw.replace(/^\uFEFF/, "")));
  } catch {
    throw Error("LEDGER_CORRUPT");
  }
}
export function intentDigest({
  requestId,
  expectedRev,
  expectedToken,
  plannedBlocksHash,
  plannedBindings,
  asOfDate,
  baselineDigest,
}) {
  return sha16(
    JSON.stringify([
      requestId,
      expectedRev,
      expectedToken,
      plannedBlocksHash,
      plannedBindings,
      asOfDate,
      baselineDigest,
    ]),
  );
}
export const baselineDigest = (n) =>
  sha16(
    JSON.stringify([
      n.lastSyncedRev,
      n.baselineHash,
      n.baselineBlocks,
      n.pullGen,
      n.blockBindings,
    ]),
  );
let verifyLock;
export function assertLock() {
  check(verifyLock?.(), "LOCK_LOST");
}
export function saveLedger(l) {
  const tmp = file + "." + crypto.randomUUID();
  try {
    try {
      validate(l);
    } catch {
      throw Error("LEDGER_CORRUPT");
    }
    fs.writeFileSync(tmp, JSON.stringify(l, null, 2), {
      mode: 0o600,
      flag: "wx",
      flush: true,
    });
    assertLock();
    fs.renameSync(tmp, file);
  } finally {
    fs.rmSync(tmp, { force: true });
  }
}
export function withLock(fn) {
  const dir = path.dirname(file),
    lock = path.join(dir, "bridge.lock");
  fs.mkdirSync(dir, { recursive: true });
  const timestamp = Date.now();
  const token = JSON.stringify({
    pid: process.pid,
    timestamp,
    lockToken: [process.pid, timestamp, crypto.randomUUID()].join(":"),
  });
  function release(p) {
    try {
      if (fs.readFileSync(p, "utf8") === token) fs.unlinkSync(p);
    } catch (e) {
      if (e.code !== "ENOENT") throw e;
    }
  }
  function acquire(p, depth = 0) {
    try {
      fs.writeFileSync(p, token, { flag: "wx", mode: 0o600 });
      return;
    } catch (e) {
      if (e.code !== "EEXIST") throw e;
    }
    check(depth < 4, "BRIDGE_LOCKED");
    const raw = fs.readFileSync(p, "utf8");
    let owner;
    try {
      owner = JSON.parse(raw);
    } catch {}
    const stamp = owner?.timestamp ?? owner?.createdAt;
    const age =
      Date.now() -
      (typeof stamp === "number"
        ? stamp
        : Date.parse(stamp) || fs.statSync(p).mtimeMs);
    check(age > 900000, "BRIDGE_LOCKED");
    if (Number.isInteger(owner?.pid) && owner.pid > 0) {
      try {
        process.kill(owner.pid, 0);
        throw Error("BRIDGE_LOCKED");
      } catch (e) {
        check(e.code === "ESRCH", "BRIDGE_LOCKED");
      }
    }
    // Serialize recovery attempts, including recovery of an abandoned guard.
    const guard = p + ".recover";
    acquire(guard, depth + 1);
    try {
      check(fs.readFileSync(p, "utf8") === raw, "BRIDGE_LOCKED");
      const stale = p + ".stale." + crypto.randomUUID();
      fs.renameSync(p, stale);
      try {
        fs.writeFileSync(p, token, { flag: "wx", mode: 0o600 });
      } catch (e) {
        check(e.code !== "EEXIST", "BRIDGE_LOCKED");
        throw e;
      } finally {
        fs.unlinkSync(stale);
      }
    } finally {
      release(guard);
    }
  }
  acquire(lock);
  verifyLock = () => {
    try {
      return fs.readFileSync(lock, "utf8") === token;
    } catch {
      return false;
    }
  };
  try {
    return fn(loadLedger());
  } finally {
    verifyLock = undefined;
    release(lock);
  }
}
export function recordIntent(l, n, k, v) {
  check(safe(k));
  n.pendingIntents[k] = v;
  saveLedger(l);
}
export function clearIntent(l, n, k) {
  delete n.pendingIntents[k];
  saveLedger(l);
}
export function commitIntent(l, n, k, v) {
  n.committedKeys[k] = { ...v, syncedAt: now() };
  if (v.action === "inbox_task_add")
    n.inboxCommittedBlocks[v.blockId] = {
      dedupeKey: k,
      fingerprint: v.fingerprint,
    };
  clearIntent(l, n, k);
}
export function snapshot(n, d) {
  n.lastSyncedRev = d.rev;
  n.lastSyncedAt = now();
  n.baselineHash = d.contentHash || null;
  n.baselineBlocks = canonical(d.blocks).map((b) =>
    isSensitiveText(b.text) ? { ...b, text: "[redacted]" } : b,
  );
}
export function bind(n, bindings) {
  for (const {
    blockId,
    sagnexTaskId = null,
    sagnexEventId = null,
    sagnexTaskTitle = null,
    sagnexEventTitle = null,
  } of bindings) {
    check(
      safe(blockId) && isUUID(sagnexEventId) && isUUID(sagnexTaskId),
      "INVALID_BINDING",
    );
    n.blockBindings[blockId] = {
      sagnexTaskId,
      sagnexEventId,
      sagnexTaskTitle,
      sagnexEventTitle,
      boundAt: now(),
    };
  }
}
export const flag = (name) => {
  const i = process.argv.indexOf("--" + name);
  return i < 0 ? undefined : process.argv[i + 1];
};
const limit = 256 * 1024;
function payloadFile(p) {
  const root = path.resolve(
    process.env.SAGNEX_SLIP_PAYLOAD_DIR ||
      path.join(
        process.env.LOCALAPPDATA || path.join(os.homedir(), ".local", "share"),
        "SagnexSlipBridge",
        "payloads",
      ),
  );
  function inside(dir, f) {
    const rel = path.relative(dir, f);
    check(
      rel &&
        !path.isAbsolute(rel) &&
        !rel.split(/[\\/]/).includes("..") &&
        !rel.includes(":"),
      "INVALID_INPUT_PATH",
    );
  }
  const full = path.resolve(p);
  inside(root, full);
  check(!fs.lstatSync(root).isSymbolicLink(), "INVALID_INPUT_PATH");
  const real = fs.realpathSync(full);
  inside(fs.realpathSync(root), real);
  const stat = fs.statSync(real);
  check(stat.isFile() && stat.nlink === 1, "INVALID_INPUT_PATH");
  const fd = fs.openSync(real, "r");
  const opened = fs.fstatSync(fd);
  if (
    opened.dev !== stat.dev ||
    opened.ino !== stat.ino ||
    opened.nlink !== 1
  ) {
    fs.closeSync(fd);
    throw Error("INVALID_INPUT_PATH");
  }
  return fd;
}
export function input(optional = false) {
  const p = flag("input-file");
  check(p || !process.argv.includes("--input-file"), "INVALID_INPUT_PATH");
  if (!p && optional && process.stdin.isTTY) return {};
  const fd = p ? payloadFile(p) : 0;
  const data = Buffer.alloc(limit + 1);
  let size = 0;
  try {
    while (size <= limit) {
      const count = fs.readSync(fd, data, size, data.length - size, null);
      if (!count) break;
      size += count;
    }
  } finally {
    if (p) fs.closeSync(fd);
  }
  check(size <= limit, "INPUT_TOO_LARGE");
  if (!size && optional && !p) return {};
  try {
    return JSON.parse(data.toString("utf8", 0, size).replace(/^\uFEFF/, ""));
  } catch {
    throw Error("INVALID_JSON");
  }
}
export function run(fn) {
  try {
    if (process.argv.includes("--input-file"))
      check(
        process.argv.filter((a) => a === "--input-file").length === 1 &&
          [
            "apply",
            "commit-catchup",
            "commit-safe",
            "ack-local",
            "record-proposals",
            "mark-synced",
            "match-diff",
            "record-pull",
          ].includes(process.argv[2]),
        "INVALID_INPUT_PATH",
      );
    console.log(
      JSON.stringify(
        withLock((l) => fn(l, process.argv[2])),
        (k, v) =>
          typeof v === "string" && isSensitiveText(v) ? "[redacted]" : v,
      ),
    );
  } catch (e) {
    console.error(/^[A-Z_]+$/.test(e.message) ? e.message : "BRIDGE_ERROR");
    process.exitCode = 1;
  }
}
if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  run((l, cmd = "status") => {
    const noteId = flag("note-id") || "today";
    check(["today", "scratch"].includes(noteId));
    const n = l.notes[noteId],
      rev = Number(flag("rev"));
    if (cmd === "match-diff") return { noteId, ...matchDiff(n, input()) };
    if (cmd !== "status") {
      check(Number.isSafeInteger(rev) && rev > 0);
      if (cmd === "record-pull") {
        const p = input();
        // Legacy empty-page initialization only. Bindings require live apply.
        check(
          !n.replaceIntent &&
            !Object.keys(n.pendingIntents).length &&
            !Object.keys(n.blockBindings).length &&
            !n.baselineHash &&
            !n.baselineBlocks.length &&
            !p.replaceBindings &&
            Array.isArray(p.bindings ?? []) &&
            Array.isArray(p.blocks ?? []) &&
            !(p.bindings ?? []).length &&
            !(p.blocks ?? []).length &&
            !p.contentHash &&
            (!n.lastSyncedRev || n.lastSyncedRev === rev),
          "USE_MORNING_APPLY",
        );
        snapshot(n, { ...p, rev, blocks: p.blocks || [] });
        n.lastPulledAt = now();
        n.pullGen++;
      } else {
        check(cmd === "mark-synced");
        const p = input(true),
          items = (p.committed || []).filter((i) => safe(i.dedupeKey));
        for (const i of items) {
          n.committedKeys[i.dedupeKey] = {
            action: "comment",
            ...i,
            syncedAt: now(),
          };
          delete n.pendingIntents[i.dedupeKey];
        }
        if (
          (items.length || process.argv.includes("--allow-empty-advance")) &&
          rev > n.lastSyncedRev &&
          !Object.keys(n.pendingIntents).length
        )
          snapshot(n, { ...p, rev, blocks: p.blocks || [] });
      }
      saveLedger(l);
    }
    return {
      ok: true,
      ledgerPath: file,
      noteId,
      lastSyncedRev: n.lastSyncedRev,
      lastPulledAt: n.lastPulledAt,
      bindingCount: Object.keys(n.blockBindings).length,
      committedCount: Object.keys(n.committedKeys).length,
      blockBindings: n.blockBindings,
    };
  });
}
