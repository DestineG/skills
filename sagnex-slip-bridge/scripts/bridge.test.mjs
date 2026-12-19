import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import { sha16, isSensitiveText } from "./bridge-ledger.mjs";

import { mock, isolatedEnv } from "./bridge-fixture.mjs";
const block = (id, text, type = "check", parentId = null) => ({
  id,
  text,
  type,
  parentId,
  indent: parentId ? 1 : 0,
  checked: false,
});
const base = [
  block("a", "task"),
  block("b_a_ctx", "上次进展：seed", "text", "a"),
  { ...block("b", "another"), checked: true },
];
const bindings = [
  {
    blockId: "a",
    sagnexEventId: "33333333-3333-4333-8333-333333333333",
    sagnexTaskId: "11111111-1111-4111-8111-111111111111",
  },
  {
    blockId: "b",
    sagnexEventId: "33333333-3333-4333-8333-333333333333",
    sagnexTaskId: "22222222-2222-4222-8222-222222222222",
  },
];
function setup(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "bridge-test-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = (f) => path.join(dir, f);
  const put = (f, x) =>
    fs.writeFileSync(file(f), typeof x === "string" ? x : JSON.stringify(x));
  const get = (f) => JSON.parse(fs.readFileSync(file(f)));
  put("cli.mjs", mock);
  put("cli.cmd", '@echo off\r\nnode "%~dp0cli.mjs" %*\r\n');
  fs.mkdirSync(file("payloads"));
  const env = {
    ...isolatedEnv(dir),
    SAGNEX_SLIP_PAYLOAD_DIR: file("payloads"),
    SAGNEX_SLIP_LEDGER_PATH: file("ledger.json"),
    SAGNEX_SLIP_CLI_PATH: file("cli.mjs"),
    SAGNEX_CLI_PATH: file("cli.cmd"),
    SAGNEX_NOW_ISO: "2026-12-18T00:30:00Z",
    SAGNEX_INBOX_EVENT_ID: "box",
  };
  const doc = (id) => ({
    id,
    rev: 1,
    casToken: "tok",
    contentHash: "bbbbbbbbbbbbbbbb",
    updatedAt: "2026-12-17T19:59:59Z",
    blocks: [],
  });
  const db = { today: doc("today"), scratch: doc("scratch") };
  function call(cmd, p, flags = [], error) {
    put("db", db);
    const script = ["inspect", "apply", "commit-catchup"].includes(cmd)
      ? "morning-pull"
      : [
            "collect",
            "ack-local",
            "commit-safe",
            "record-proposals",
            "resolve-proposal",
          ].includes(cmd)
        ? "evening-push"
        : "bridge-ledger";
    const stdin = typeof p === "string" ? p : p ? JSON.stringify(p) : "";
    const r = spawnSync(
      process.execPath,
      [path.join(import.meta.dirname, script + ".mjs"), cmd, ...flags],
      { cwd: dir, env, encoding: "utf8", input: stdin },
    );
    Object.assign(db, get("db"));
    if (error) {
      assert.notEqual(r.status, 0);
      assert.match(r.stderr, error);
      return;
    }
    assert.equal(r.status, 0, r.stderr);
    return JSON.parse(r.stdout);
  }
  function seed() {
    db.today.blocks = structuredClone(base);
    db.today.rev = 2;
    db.today.blocks[0].checked = true;
    // Seed the private historical fixture without giving record-pull live binding rights.
    call("record-pull", { bindings: [] }, ["--rev", "1"]);
    const l = get("ledger.json");
    l.notes.today.baselineBlocks = base;
    for (const { blockId, ...link } of bindings)
      l.notes.today.blockBindings[blockId] = link;
    put("ledger.json", l);
  }
  const log = () =>
    fs
      .readFileSync(file("log"), "utf8")
      .trim()
      .split("\n")
      .map((x) => JSON.parse(x));
  return {
    call,
    env,
    seed,
    db,
    get,
    put,
    file,
    log,
    ledger: () => get("ledger.json").notes,
  };
}
const comment = (i) => ({
  type: "comment_note",
  noteId: "today",
  blockId: i.blockId,
  dedupeKey: i.dedupeKey,
  sagnexTaskId: i.sagnexTaskId,
  content: i.content,
});
const add = (i) => ({
  ...i,
  type: "inbox_task_add",
  title: i.text,
  expectedInboxRevision: 3,
});
test("corruption fails closed, live lock, stale recovery, v1 empty advance", (t) => {
  const { call, put, file, get } = setup(t);
  for (const raw of ["{", "{}", '{"schemaVersion":2,"notes":{}}']) {
    put("ledger.json", raw);
    call("status", null, [], /LEDGER_CORRUPT/);
    assert.equal(fs.readFileSync(file("ledger.json"), "utf8"), raw);
  }
  put("ledger.json", {
    schemaVersion: 1,
    notes: {
      today: { lastSyncedRev: 1, blockBindings: {}, committedKeys: {} },
    },
  });
  put("bridge.lock", { pid: process.pid, timestamp: 1 });
  call("status", null, [], /BRIDGE_LOCKED/);
  put("bridge.lock", { pid: 99999999, timestamp: 1 });
  assert.equal(
    call("mark-synced", { committed: [] }, ["--rev", "4"]).lastSyncedRev,
    1,
  );
  assert.equal(get("ledger.json").schemaVersion, 2);
  assert.equal(
    call("mark-synced", null, ["--rev", "4", "--allow-empty-advance"])
      .lastSyncedRev,
    4,
  );
});
test("CAS, clean paper, archive and stable request", (t) => {
  const { call, get, log, ledger } = setup(t);
  const s = call("inspect");
  assert.equal(s.canAutoReplace, true);
  assert.equal(s.events.length, 1);
  const p = { expectedRev: 1, expectedToken: "tok", blocks: base, bindings };
  call("apply", { ...p, expectedToken: "x" }, [], /CAS_CONFLICT/);
  for (const text of [
    "!done",
    "!pause",
    "#T2",
    "<!-- task:",
    "7c60dd37-877b-4031-ab33-fbd3f9feefa5",
  ])
    call("apply", { ...p, blocks: [block("a", text)] }, [], /DIRTY_PAPER/);
  assert.equal(call("apply", p).rev, 2);
  assert.deepEqual(get("request"), {
    expectedRev: 1,
    expectedToken: "tok",
    blocks: base,
    noteId: "today",
    archivePrevious: true,
    requestId: "morning-pull-2026-12-18-r1",
  });
  assert.equal(ledger().today.baselineHash, "aaaaaaaaaaaaaaaa");
  assert.ok(!log().flat().includes("scratch"));
});
for (const bad of [true, false])
  test("replay match required " + bad, (t) => {
    const { call, db } = setup(t);
    db.step = bad ? 1 : 2;
    db.bad = bad;
    const r = call(
      "apply",
      { expectedRev: 1, expectedToken: "tok", blocks: base, bindings },
      [],
      /REPLAY_MISMATCH/,
    );
    assert.equal(r, undefined);
  });
test("04:00 boundary and catchup", (t) => {
  const { seed, db, call, ledger } = setup(t);
  seed();
  const s = call("inspect");
  assert.ok(s.needsCatchup);
  const actions = s.catchup.map(comment);
  db.today.updatedAt = "2026-12-17T20:00:00Z";
  assert.equal(call("inspect").reason, "MORNING_LOCAL_EDITS");
  call(
    "apply",
    { expectedRev: 2, expectedToken: "tok", blocks: base, bindings },
    [],
    /LOCAL_EDITS/,
  );
  call("commit-catchup", { actions }, [], /CATCHUP_NOT_ALLOWED/);
  db.today.updatedAt = "2026-12-17T19:59:59Z";
  assert.ok(call("commit-catchup", { actions }).canAutoReplace);
  assert.equal(ledger().today.lastSyncedRev, 2);
});
test("expired snapshot, checkbox direction, seed, moved parent and redaction", (t) => {
  const { seed, db, call, log } = setup(t);
  seed();
  db.today.blocks[2].checked = false;
  db.today.blocks.push(
    block("c", "note", "text", "a"),
    block("d", "orphan", "text", "x"),
    block("e", "sk-abcd", "text", "a"),
  );
  db.scratch.blocks = [block("f", "password=abcdef")];
  const r = call("collect");
  assert.equal(r.checkedMapped.length, 1);
  assert.deepEqual(
    r.indentedNotesMapped.map((i) => i.text),
    ["note"],
  );
  assert.equal(r.sensitiveSkipped.length, 2);
  assert.doesNotMatch(JSON.stringify(r), /abcd|seed/);
  assert.deepEqual(
    log()
      .filter((a) => ["diff", "read"].includes(a[0]))
      .map((a) => a.slice(0, 2)),
    [
      ["diff", "today"],
      ["read", "today"],
      ["read", "scratch"],
    ],
  );
  db.today.blocks[0].text = "drift";
  assert.equal(call("collect").checkedMapped.length, 0);
  for (const key of [
    "GHp_",
    "gho_",
    "AKIA",
    "AIza",
    "-----BEGIN ",
    "Bearer abc",
    "passwd=",
    "secret=",
    "api_key=",
  ])
    assert.ok(isSensitiveText(key));
});
test("allowlist, receipts before writes, retry and replay", (t) => {
  const { seed, db, call, ledger, log } = setup(t);
  seed();
  db.scratch.blocks = [block("x", "buy bread")];
  const r = call("collect"),
    c = comment(r.checkedMapped[0]),
    i = add(r.scratch[0]);
  for (const a of [
    { ...c, sagnexTaskId: "other" },
    { ...c, type: "done" },
    { ...i, eventId: "other" },
    { ...i, title: "fake" },
    { ...c, content: "Bearer key" },
  ])
    call(
      "commit-safe",
      { actions: [c, a] },
      [],
      /UNBOUND|FORBIDDEN|INVALID|UNSAFE/,
    );
  const actions = [c, i];
  db.archived = "yes";
  assert.equal(
    call("commit-safe", { actions: [i] }).results[0].error,
    "INBOX_ARCHIVED",
  );
  db.archived = null;
  assert.equal(
    call("commit-safe", { actions: [{ ...i, expectedInboxRevision: 2 }] })
      .results[0].error,
    "REVISION_CONFLICT",
  );
  db.fail = "comment";
  assert.equal(call("commit-safe", { actions }).ok, false);
  assert.equal(ledger().today.lastSyncedRev, 1);
  assert.ok(ledger().today.pendingIntents[c.dedupeKey]);
  db.fail = null;
  assert.ok(call("commit-safe", { actions }).ok);
  call("commit-safe", { actions });
  const writes = log().filter((a) => ["task", "comment"].includes(a[0]));
  const key =
    "slip-ev-cmt-" +
    sha16(c.dedupeKey + ":11111111-1111-4111-8111-111111111111");
  assert.deepEqual(
    writes.map((a) => a.at(-1)),
    [key, "slip-ev-inb-" + sha16(i.dedupeKey), key],
  );
  assert.equal(ledger().today.lastSyncedRev, 2);
  assert.equal(call("collect").scratch.length, 0);
});
test("pending, dismissal and changed fingerprint", (t) => {
  const { db, call } = setup(t);
  db.scratch.blocks = [block("x", "idea", "text")];
  const p = {
    ...call("collect").scratch[0],
    category: "project",
    title: "idea",
    suggestedAction: "review",
  };
  call("record-proposals", { proposals: [p] });
  assert.equal(call("collect").skipped[0].status, "pending");
  assert.equal(call("inspect").pendingProposals, 1);
  call("resolve-proposal", null, [
    "--proposal-id",
    "P1",
    "--status",
    "dismissed",
  ]);
  assert.equal(call("collect").skipped[0].status, "dismissed");
  db.scratch.blocks[0].text = "edited";
  assert.notEqual(call("collect").scratch[0].fingerprint, p.fingerprint);
});
test("v1 reconstructs the previous checkbox from a matching diff", (t) => {
  const { db, put, call } = setup(t);
  const blockBindings = {
    a: { ...bindings[0] },
  };
  put("ledger.json", {
    schemaVersion: 1,
    notes: { today: { blockBindings, committedKeys: {}, lastSyncedRev: 1 } },
  });
  db.today.blocks = structuredClone(base);
  db.today.blocks[0].checked = true;
  db.today.rev = 2;
  db.diff = {
    noteId: "today",
    fromRev: 1,
    toRev: 2,
    checkedChanged: [
      { blockId: "a", before: false, after: true, text: "task" },
    ],
    added: [],
    updated: [],
    removed: [],
  };
  assert.equal(call("collect").checkedMapped.length, 1);
  assert.equal(call("match-diff", db.diff).checkedMapped.length, 1);
  db.diff.toRev = 3;
  assert.equal(call("collect").checkedMapped.length, 0);
});
test("mixed catchup preserves unmapped handwriting after safe progress", (t) => {
  const { db, seed, call, ledger } = setup(t);
  seed();
  db.today.blocks.push(block("local", "handwriting", "text"));
  const s = call("inspect");
  assert.ok(s.hasUnmappedLocalEdits);
  const r = call("commit-catchup", { actions: s.catchup.map(comment) });
  assert.ok(r.ok);
  assert.equal(r.canAutoReplace, false);
  assert.equal(ledger().today.lastSyncedRev, 1);
  assert.equal(call("inspect").catchup.length, 0);
});

const pull = { expectedRev: 1, expectedToken: "tok", blocks: base, bindings };
const proposal = (i, category = "project") => ({
  ...i,
  title: "review",
  category,
  suggestedAction: "ask",
});
test("apply binds only UUID tasks under current Focus and uses authoritative titles", (t) => {
  const { call, db, ledger, log } = setup(t);
  for (const patch of [
    { sagnexTaskId: "arbitrary" },
    { sagnexEventId: "other" },
    { sagnexTaskId: bindings[0].sagnexEventId },
    { sagnexEventId: bindings[1].sagnexTaskId },
  ]) {
    call(
      "apply",
      { ...pull, bindings: [{ ...bindings[0], ...patch }] },
      [],
      /INVALID_BINDING|NOT_IN_FOCUS/,
    );
  }
  db.wrongEvent = true;
  call("apply", pull, [], /NOT_IN_FOCUS/);
  assert.equal(log().filter((a) => a[0] === "replace").length, 0);
  db.wrongEvent = false;
  call("apply", {
    ...pull,
    bindings: [{ ...bindings[0], sagnexTaskTitle: "forged" }],
  });
  assert.equal(ledger().today.blockBindings.a.sagnexTaskTitle, "task");
  assert.equal(ledger().today.blockBindings.a.sagnexEventTitle, "Real event");
});
test("legacy free-form task binding cannot authorize a comment", (t) => {
  const { seed, call, put, get } = setup(t);
  seed();
  const l = get("ledger.json");
  l.notes.today.blockBindings.a.sagnexTaskId = "freeform";
  put("ledger.json", l);
  call("collect", null, [], /LEDGER_CORRUPT/);
});
test("same rev with changed hash cannot replace", (t) => {
  const { call, db } = setup(t);
  call("apply", pull);
  db.today.contentHash = "cccccccccccccccc";
  assert.equal(call("inspect").canAutoReplace, false);
  call(
    "apply",
    { ...pull, expectedRev: 2, expectedToken: "new" },
    [],
    /BASELINE_HASH_DRIFT/,
  );
});
for (const fail of ["crashBefore", "crashAfter"])
  test("recover " + fail + " without duplicate archival", (t) => {
    const { call, db, ledger, log } = setup(t);
    db[fail] = true;
    call("apply", pull, [], /CLI_FAILURE/);
    const intent = ledger().today.replaceIntent;
    assert.equal(intent.expectedRev, 1);
    assert.ok(intent.plannedBlocksHash);
    assert.equal(call("inspect").reason, "REPLACE_PENDING");
    db[fail] = false;
    call(
      "apply",
      {
        ...pull,
        blocks: [{ ...base[0], text: "task changed" }, ...base.slice(1)],
      },
      [],
      /REPLACE_INTENT_CONFLICT/,
    );
    const r = call("apply", { resume: true });
    assert.equal(db.archives, 1);
    assert.equal(db.requests.length, fail === "crashBefore" ? 1 : 2);
    assert.deepEqual(db.requests[0], db.requests.at(-1));
    assert.equal(r.requestId, intent.requestId);
    assert.equal(r.rev, 2);
    assert.equal(ledger().today.replaceIntent, null);
    assert.equal(ledger().today.pullGen, 1);
    assert.equal(log().filter((a) => a[0] === "replace").length, 2);
  });
test("Inbox retry reuses argv with revision 3 even after server reaches revision 4", (t) => {
  const { call, db, ledger, log } = setup(t);
  db.scratch.blocks = [block("x", "buy bread")];
  const i = add(call("collect").scratch[0]);
  db.fail = "task";
  assert.equal(call("commit-safe", { actions: [i] }).ok, false);
  const intent = ledger().scratch.pendingIntents[i.dedupeKey];
  assert.equal(intent.expectedInboxRevision, 3);
  db.revision = 4;
  db.fail = null;
  assert.equal(
    call("commit-safe", { actions: [{ ...i, expectedInboxRevision: 4 }] }).ok,
    true,
  );
  assert.deepEqual(
    log().filter((a) => a[0] === "task"),
    [intent.argv, intent.argv],
  );
  assert.equal(ledger().scratch.inboxCommittedBlocks.x.dedupeKey, i.dedupeKey);
  db.scratch.blocks[0].text = "buy apples";
  db.scratch.rev++;
  const edited = call("collect").scratch[0];
  assert.equal(edited.requiresProposal, true);
  call("commit-safe", { actions: [add(edited)] }, [], /INVALID_INBOX_ACTION/);
  assert.equal(
    call("record-proposals", { proposals: [proposal(edited)] }).recorded.length,
    1,
  );
  assert.equal(log().filter((a) => a[0] === "task").length, 2);
});
test("a new generation recognizes a second check and note on reused b_ncu", (t) => {
  const { call, db } = setup(t);
  const page = {
    ...pull,
    blocks: [block("b_ncu", "task")],
    bindings: [{ ...bindings[0], blockId: "b_ncu" }],
  };
  const keys = [];
  for (let i = 0; i < 2; i++) {
    call("apply", {
      ...page,
      expectedRev: db.today.rev,
      expectedToken: db.today.casToken,
    });
    db.today.blocks[0].checked = true;
    db.today.blocks.push(block("note", "ok", "text", "b_ncu"));
    db.today.rev++;
    db.today.contentHash = sha16("checked" + i);
    const r = call("collect"),
      actions = [...r.checkedMapped, ...r.indentedNotesMapped].map(comment);
    assert.equal(actions.length, 2);
    assert.ok(call("commit-safe", { actions }).ok);
    keys.push(...actions.map((a) => a.dedupeKey));
  }
  assert.equal(new Set(keys).size, 4);
});
test("Chinese credentials and long tokens are redacted and cannot be acknowledged", (t) => {
  const { call, db } = setup(t);
  const secrets = [
    "密码：abc",
    "验证码 1234",
    "私钥: xxx",
    "授权码=abc",
    "密钥：123",
    "口令 test",
    "Q".repeat(48),
  ];
  db.scratch.blocks = secrets.map((s, i) => block("s" + i, s));
  const r = call("collect");
  assert.equal(r.sensitiveSkipped.length, secrets.length);
  for (const secret of secrets) assert.ok(!JSON.stringify(r).includes(secret));
  call(
    "ack-local",
    {
      items: [
        {
          noteId: "scratch",
          blockId: "s0",
          dedupeKey: sha16("s0:" + secrets[0]),
          fingerprint: sha16("s0:" + secrets[0]),
        },
      ],
    },
    [],
    /INVALID_LOCAL_ACK/,
  );
});
test("semantic ledger corruption fails closed and release checks lock token", (t) => {
  const { seed, call, put, get, db } = setup(t);
  seed();
  const l = get("ledger.json");
  for (const k of [
    "blockBindings",
    "committedKeys",
    "pendingIntents",
    "proposedKeys",
    "dismissedKeys",
    "reviewedLocalKeys",
    "inboxCommittedBlocks",
    "lastSyncedRev",
  ]) {
    const broken = structuredClone(l);
    broken.notes.today[k] = k === "lastSyncedRev" ? -1 : [];
    put("ledger.json", broken);
    call("status", null, [], /LEDGER_CORRUPT/);
    assert.deepEqual(get("ledger.json"), broken);
  }
  put("ledger.json", l);
  db.steal = true;
  call("inspect");
  assert.equal(get("bridge.lock").lockToken, "different");
});
test("bounded stdin and payload directory confinement", (t) => {
  const { call, put, file } = setup(t);
  const data = { bindings: [] };
  put("payloads/ok.json", data);
  put("outside.json", data);
  const args = ["--rev", "1", "--input-file"];
  assert.ok(call("record-pull", null, [...args, file("payloads/ok.json")]).ok);
  call(
    "record-pull",
    null,
    [...args, "payloads/../outside.json"],
    /INVALID_INPUT_PATH/,
  );
  call(
    "commit-safe",
    null,
    ["--input-file", file("outside.json")],
    /INVALID_INPUT_PATH/,
  );
  call(
    "apply",
    null,
    ["--input-file", file("outside.json")],
    /INVALID_INPUT_PATH/,
  );
  assert.ok(
    call("record-pull", JSON.stringify(data).padEnd(256 * 1024), ["--rev", "1"])
      .ok,
  );
  call(
    "record-pull",
    JSON.stringify(data).padEnd(256 * 1024 + 1),
    ["--rev", "1"],
    /INPUT_TOO_LARGE/,
  );
});
test("acknowledging L4 and recording pending L3 unblocks the next morning", (t) => {
  const { call, db, ledger } = setup(t);
  db.today.blocks = [
    block("idea", "idea", "text"),
    block("local", "journal", "text"),
  ];
  db.scratch.blocks = [block("sub", "detail", "text", "idea")];
  const r = call("collect");
  call("record-proposals", { proposals: [proposal(r.unmappedToday[0])] });
  assert.equal(call("inspect").canAutoReplace, false);
  call("ack-local", { items: [r.unmappedToday[1], r.scratch[0]] });
  assert.equal(ledger().today.lastSyncedRev, db.today.rev);
  const s = call("inspect");
  assert.ok(s.canAutoReplace);
  assert.equal(s.pendingProposals, 1);
  assert.equal(call("collect").scratch.length, 0);
  call("apply", pull);
  assert.equal(call("inspect").pendingProposals, 1);
});
test("automatic progress and a done proposal coexist independently", (t) => {
  const { call, seed, ledger } = setup(t);
  seed();
  const i = call("collect").checkedMapped[0];
  call("commit-safe", { actions: [comment(i)] });
  const p = { proposals: [proposal(i, "done")] };
  assert.equal(call("record-proposals", p).recorded.length, 1);
  assert.equal(call("record-proposals", p).recorded.length, 0);
  assert.equal(
    ledger().today.proposedKeys[sha16("done:" + i.dedupeKey)].status,
    "pending",
  );
  assert.equal(
    ledger().today.committedKeys[i.dedupeKey].action,
    "comment_note",
  );
});

test("v1 without a baseline protects newer post-cutoff revisions even with an empty semantic diff", (t) => {
  const { db, put, call } = setup(t);
  put("ledger.json", {
    schemaVersion: 1,
    notes: {
      today: { lastSyncedRev: 1, committedKeys: {}, blockBindings: {} },
    },
  });
  db.today.blocks = base;
  db.today.rev = 2;
  db.today.updatedAt = "2026-12-17T20:00:00Z";
  db.diff = {
    fromRev: 1,
    toRev: 2,
    noteId: "today",
    added: [],
    removed: [],
    updated: [],
    checkedChanged: [],
  };
  assert.equal(call("inspect").reason, "MORNING_LOCAL_EDITS");
  db.today.updatedAt = "2026-12-17T19:59:59Z";
  assert.equal(call("inspect").canAutoReplace, true);
  delete db.diff;
  assert.equal(call("inspect").canAutoReplace, false);
});
test("local acknowledgement cannot silently discard L1 or L2", (t) => {
  const { seed, db, call } = setup(t);
  seed();
  db.scratch.blocks = [block("id", "buy bread")];
  const r = call("collect");
  for (const item of [r.checkedMapped[0], r.scratch[0]])
    call("ack-local", { items: [item] }, [], /INVALID_LOCAL_ACK/);
});

test("task Focus permits only the exact event and task pair", (t) => {
  const { call, db, log } = setup(t);
  const id = bindings[0].sagnexEventId;
  const task = { id: bindings[0].sagnexTaskId, eventId: id };
  db.group = {
    event: { id, isEventFocused: true },
    isEventFocused: false,
    tasks: [task],
  };
  const s = call("inspect");
  assert.deepEqual(
    s.events[0].tasks.map((t) => t.id),
    [task.id],
  );
  call("apply", pull, [], /NOT_IN_FOCUS/);
  db.group = {
    event: { id, isEventFocused: false },
    tasks: [{ ...task, eventId: bindings[1].sagnexTaskId }],
  };
  call("apply", { ...pull, bindings: [bindings[0]] }, [], /NOT_IN_FOCUS/);
  db.group.tasks = [task];
  call("apply", { ...pull, bindings: [bindings[0]] });
  assert.equal(log().filter((a) => a[0] === "replace").length, 1);
});
test("hash drift before cutoff cannot generate a comment or be advanced", (t) => {
  const { call, db, log, ledger } = setup(t);
  call("apply", pull);
  db.today.blocks[0].checked = true;
  db.today.contentHash = sha16("drift");
  const s = call("inspect");
  assert.equal(s.hashDrift, true);
  assert.equal(s.reason, "BASELINE_HASH_DRIFT");
  assert.equal(s.needsCatchup, false);
  assert.equal(s.canAutoReplace, false);
  assert.deepEqual(s.catchup, []);
  const c = call("collect");
  assert.deepEqual(c.driftedNotes, ["today"]);
  assert.deepEqual(c.checkedMapped, []);
  call("commit-catchup", { actions: [] }, [], /BASELINE_HASH_DRIFT/);
  call("commit-safe", { actions: [], advanceTodayRev: 2 });
  assert.equal(ledger().today.baselineHash, "aaaaaaaaaaaaaaaa");
  assert.ok(!log().some((a) => a[0] === "comment"));
});
test("lost receipt reconciles the identical request after an unchecked box disappears", (t) => {
  const { call, db, ledger, log } = setup(t);
  call("apply", pull);
  db.today.rev++;
  db.today.contentHash = sha16("checked");
  db.today.blocks[0].checked = true;
  const action = comment(call("collect").checkedMapped[0]);
  db.fail = "comment";
  assert.equal(call("commit-safe", { actions: [action] }).ok, false);
  const intent = ledger().today.pendingIntents[action.dedupeKey];
  db.today.rev++;
  db.today.contentHash = "aaaaaaaaaaaaaaaa";
  db.today.blocks[0].checked = false;
  db.fail = null;
  assert.equal(call("inspect").reason, "PENDING_INTENTS");
  assert.deepEqual(call("collect").checkedMapped, []);
  assert.ok(call("commit-catchup", { actions: [] }).ok);
  assert.deepEqual(ledger().today.pendingIntents, {});
  assert.equal(
    ledger().today.committedKeys[action.dedupeKey].idempotencyKey,
    intent.idempotencyKey,
  );
  assert.deepEqual(
    log().filter((a) => a[0] === "comment"),
    [intent.argv, intent.argv],
  );
  assert.ok(call("inspect").canAutoReplace);
});
test("invalid baseline hash, receipt or binding is ledger corruption", (t) => {
  const { seed, get, put, call } = setup(t);
  seed();
  const l = get("ledger.json");
  for (const patch of [
    { baselineHash: "fake" },
    { committedKeys: { k: { action: "done" } } },
    { committedKeys: { k: { syncedAt: "now" } } },
    { committedKeys: { k: { action: "replace", syncedAt: "now" } } },
    { blockBindings: { a: { sagnexTaskId: "not-a-uuid" } } },
  ]) {
    const broken = structuredClone(l);
    Object.assign(broken.notes.today, patch);
    put("ledger.json", broken);
    call("status", null, [], /LEDGER_CORRUPT/);
    assert.deepEqual(get("ledger.json"), broken);
  }
});
test("spoken Chinese credentials cannot be collected or acknowledged", (t) => {
  const { db, call } = setup(t);
  const words = [
    "密码是",
    "口令是",
    "验证码为",
    "验证码是",
    "密钥是",
    "私钥为",
  ];
  db.scratch.blocks = words.map((w, i) => block("s" + i, w + "abc123", "text"));
  const r = call("collect");
  assert.equal(r.sensitiveSkipped.length, words.length);
  assert.deepEqual(r.scratch, []);
  assert.ok(!JSON.stringify(r).includes("abc123"));
  const fingerprint = sha16("s0:" + db.scratch.blocks[0].text);
  call(
    "ack-local",
    {
      items: [
        {
          noteId: "scratch",
          blockId: "s0",
          dedupeKey: fingerprint,
          fingerprint,
        },
      ],
    },
    [],
    /INVALID_LOCAL_ACK/,
  );
});

test("crossed Focus titles fail before replace, and first comments require live ownership once per event", (t) => {
  const { call, db, ledger, log } = setup(t);
  const crossed = {
    ...pull,
    blocks: [block("a", "Real event：another"), ...base.slice(1)],
  };
  call("apply", crossed, [], /BINDING_TITLE_MISMATCH/);
  assert.equal(log().filter((a) => a[0] === "replace").length, 0);
  call("apply", pull);
  db.today.rev++;
  db.today.contentHash = sha16("progress");
  db.today.blocks[0].checked = true;
  db.today.blocks.push(block("memo", "progress", "text", "a"));
  const r = call("collect");
  const actions = [...r.checkedMapped, ...r.indentedNotesMapped].map(comment);
  assert.equal(actions.length, 2);
  const count = () =>
    log().filter((a) => a[0] === "show" && a[1] === bindings[0].sagnexEventId)
      .length;
  for (const field of ["wrongEvent", "archived", "taskArchived"]) {
    db[field] = true;
    const before = count();
    const result = call("commit-safe", { actions });
    assert.equal(result.ok, false);
    assert.deepEqual(
      result.results.map((i) => i.error),
      ["TASK_OWNERSHIP_DRIFT", "TASK_OWNERSHIP_DRIFT"],
    );
    assert.equal(count(), before + 1);
    assert.deepEqual(ledger().today.pendingIntents, {});
    assert.deepEqual(ledger().today.committedKeys, {});
    assert.equal(ledger().today.lastSyncedRev, 2);
    db[field] = false;
  }
  assert.equal(log().filter((a) => a[0] === "comment").length, 0);
  const before = count();
  assert.equal(call("commit-safe", { actions }).ok, true);
  assert.equal(count(), before + 1);
  assert.equal(log().filter((a) => a[0] === "comment").length, 2);
});
test("v2 validates both UUIDs, calendar timestamps and action fields, while v1 isolates unusable identities", (t) => {
  const { call, put, get, ledger } = setup(t);
  const syncedAt = "2026-12-17T12:00:00.000Z";
  const valid = {
    action: "comment_note",
    syncedAt,
    sagnexTaskId: bindings[0].sagnexTaskId,
    idempotencyKey: "receipt",
  };
  const legacy = { action: "comment", syncedAt, sagnexTaskId: null };
  put("ledger.json", {
    schemaVersion: 1,
    notes: {
      today: {
        lastSyncedRev: 1,
        blockBindings: {
          good: bindings[0],
          bad: { ...bindings[1], sagnexEventId: "invalid" },
          missing: { sagnexEventId: bindings[1].sagnexEventId },
        },
        committedKeys: { legacy, ok: { ...valid, action: "comment" } },
      },
    },
  });
  call("mark-synced", { committed: [] }, ["--rev", "2"]);
  assert.deepEqual(Object.keys(ledger().today.blockBindings), ["good"]);
  assert.equal(ledger().today.legacyCommentKeys.legacy, true);
  assert.deepEqual(Object.keys(ledger().today.committedKeys), ["ok"]);
  const l = get("ledger.json");
  for (const receipt of [
    legacy,
    { ...valid, syncedAt: "yesterday" },
    { ...valid, syncedAt: "2026-02-30T12:00:00Z" },
    { ...valid, syncedAt: "2026-12-18" },
    { ...valid, sagnexTaskId: "bad" },
    { ...valid, idempotencyKey: " " },
    { action: "comment_note", syncedAt, sagnexTaskId: valid.sagnexTaskId },
    { ...valid, action: "inbox_task_add", blockId: " " },
    { action: "inbox_task_add", syncedAt, blockId: "x" },
  ]) {
    const broken = structuredClone(l);
    broken.notes.today.committedKeys.k = receipt;
    put("ledger.json", broken);
    call("status", null, [], /LEDGER_CORRUPT/);
    assert.deepEqual(get("ledger.json"), broken);
  }
  for (const field of ["sagnexEventId", "sagnexTaskId"]) {
    const broken = structuredClone(l);
    broken.notes.today.blockBindings.good[field] = null;
    put("ledger.json", broken);
    call("status", null, [], /LEDGER_CORRUPT/);
  }
});

test("Release notes cannot bind to Release notes translation", (t) => {
  const { call, db, log } = setup(t);
  db.titles = ["Release notes", "Release notes translation"];
  for (const text of ["Release notes", "Release n"]) {
    call(
      "apply",
      { ...pull, blocks: [block("b", text)], bindings: [bindings[1]] },
      [],
      /BINDING_TITLE_MISMATCH/,
    );
  }
  assert.ok(!log().some(([cmd]) => cmd === "replace"));
});

test("Release notes translation matches its full title despite the shorter Focus title", (t) => {
  const { call, db, ledger } = setup(t);
  db.titles = ["Release notes", "Release notes translation"];
  const result = call("apply", {
    ...pull,
    blocks: [block("b", "Release notes translation")],
    bindings: [bindings[1]],
  });
  assert.equal(result.ok, true);
  assert.equal(ledger().today.blockBindings.b.sagnexTaskTitle, db.titles[1]);
});

test("compact inspect selects the newest safe task comment and omits layout and head counts", (t) => {
  const { db, call } = setup(t);
  const id = bindings[0].sagnexEventId;
  const taskId = bindings[0].sagnexTaskId;
  const otherId = bindings[1].sagnexTaskId;
  const commentAt = (minute, content) => ({
    taskId,
    content,
    kind: "note",
    createdAt: "2026-11-11T06:" + minute + ":00Z",
  });
  const latest = commentAt("26", "准备研究低精度kernel");
  const large = "画布".repeat(25000);
  db.group = {
    event: {
      id,
      isEventFocused: true,
      previewLatestComments: [commentAt("25", "previous")],
      previewTasks: [large],
    },
    latestComments: [
      commentAt("29", "密码是hidden"),
      latest,
      commentAt("30", "  "),
      commentAt("23", "older"),
      { ...commentAt("31", "unrelated"), taskId: "elsewhere" },
    ],
  };
  const task = {
    id: taskId,
    eventId: id,
    title: "task",
    status: "ready",
    nodeKind: "head",
    headProgress: { completed: 4, total: 5 },
    positionX: 123,
    positionY: 456,
  };
  db.event = {
    id,
    title: "Event",
    kind: "project",
    priority: "high",
    dependencies: [large],
    layers: [large],
    relations: [large],
    tasks: [
      { ...task, comments: [commentAt("24", "older task comment")] },
      { ...task, id: otherId },
    ],
  };
  db.brief = {
    readyTasks: [{ ...task, description: large }],
    workspace: { projects: [db.group], inboxPendingCount: 2 },
  };
  const r = call("inspect");
  const expected = {
    content: latest.content,
    createdAt: latest.createdAt,
    kind: "note",
  };
  assert.equal(r.events[0].tasks[0].historicalOnly, true);
  assert.deepEqual(r.events[0].tasks[0].latestComment, expected);
  assert.deepEqual(
    r.latestProgress.find((p) => p.taskId === taskId).latest,
    expected,
  );
  assert.equal(r.events[0].tasks[1].latestComment, null);
  assert.equal(r.latestProgress.find((p) => p.taskId === otherId).latest, null);
  assert.equal(r.brief.readyTasks[0].id, taskId);
  assert.equal(r.brief.inboxPendingCount, 2);
  assert.ok(!Object.hasOwn(r, "focus"));
  const json = JSON.stringify(r);
  assert.doesNotMatch(
    json,
    /headProgress|positionX|positionY|previewTasks|previewLatestComments|dependencies|layers|relations|hidden|unrelated/,
  );
  assert.ok(Buffer.byteLength(json) < 20000);
});

const D = "2026-12-18";
const day = (n) =>
  new Date(Date.parse(D) + 86400000 * n).toISOString().slice(0, 10);
function deadline(t, offsets = [0], focus = [], paused = []) {
  const ctx = setup(t),
    { db } = ctx;
  const eventId = bindings[0].sagnexEventId;
  const tasks = offsets.map((n, i) => ({
    id:
      bindings[i]?.sagnexTaskId ??
      "aaaaaaaa-aaaa-4aaa-8aaa-" + String(i).padStart(12, "0"),
    eventId,
    title:
      ["核对材料", "提交报告", "整理样本", "准备讲义", "联系供应商"][i] ??
      "后备任务" + i,
    status: paused.includes(i) ? "paused" : "not_started",
    dueDate: day(n),
    nodeKind: "task",
    archivedAt: null,
  }));
  db.event = { id: eventId, title: "例行事务", tasks, archivedAt: null };
  const group = {
    event: { id: eventId, isEventFocused: true },
    isEventFocused: false,
    tasks: focus.map((i) => tasks[i]),
  };
  const items = tasks.slice(0, 15).map(({ id, title, status, dueDate }) => ({
    taskId: id,
    eventId,
    title,
    status,
    dueDate,
    eventTitle: db.event.title,
    blockerCount: 0,
  }));
  const upcomingDue = {
    asOfDate: D,
    total: tasks.length,
    overdueTotal: offsets.filter((n) => n < 0).length,
    items,
  };
  db.workspace = { projects: focus.length ? [group] : [], upcomingDue };
  db.brief = { workspace: db.workspace };
  const page = {
    ...pull,
    asOfDate: D,
    blocks: [
      block("h", "顺手推进", "heading"),
      ...tasks.map((x, i) =>
        block("k" + i, (paused.includes(i) ? "确认：" : "") + x.title),
      ),
    ],
    bindings: tasks.map(({ id, dueDate }, i) => ({
      blockId: "k" + i,
      sagnexEventId: eventId,
      sagnexTaskId: id,
      ...(offsets[i] >= -3 && offsets[i] <= 6 ? { dueDate } : {}),
    })),
  };
  return { ...ctx, page };
}
test("K02 duplicate Focus previews preserve reliable progress without hiding ambiguous records", (t) => {
  const { call, db } = deadline(t, [0], [0]);
  const latest = {
    id: "aaaaaaaa-aaaa-4aaa-8aaa-111111111111",
    taskId: db.event.tasks[0].id,
    content: "材料已核对",
    kind: "note",
    createdAt: D + "T00:05:00Z",
  };
  function inspectWith(first, other) {
    const group = db.brief.workspace.projects[0];
    group.latestComments = [first];
    group.event.previewLatestComments = [
      { ...first },
      ...(other ? [other] : []),
    ];
    const result = call("inspect");
    assert.doesNotMatch(JSON.stringify(result), /hidden/);
    const task = result.events[0].tasks[0];
    assert.equal(task.latestComment.content, latest.content);
    assert.equal(result.latestProgress[0].historicalOnly, task.historicalOnly);
    return task.historicalOnly;
  }
  assert.equal(inspectWith(latest), false);
  assert.equal(inspectWith({ ...latest, id: undefined }), true);
  for (const patch of [
    { content: "密码是hidden", createdAt: D + "T00:06:00Z" },
    { content: "密码是hidden", id: latest.id },
    { content: " " },
    { createdAt: "bad timestamp" },
    { kind: "decision", id: latest.id },
    {},
  ]) {
    assert.equal(
      inspectWith(latest, {
        ...latest,
        id: "aaaaaaaa-aaaa-4aaa-8aaa-222222222222",
        ...patch,
      }),
      true,
    );
  }
});

for (const [asOfDate, dueDate, title, label, invalid] of [
  ["2026-12-31", "2027-01-01", "提交年度总结", "（明天截止）", "（1.1 截止）"],
  [
    "2027-02-01",
    "2027-01-31",
    "国自然申报（1.31 截止）",
    "（已过期）",
    "（1.31 截止）",
  ],
  [
    "2027-01-01",
    "2026-12-31",
    "整理年度材料",
    "（原定 2026.12.31）",
    "（原定 12.31）",
  ],
]) {
  test("K02 authoritative date suffix " + title + label, (t) => {
    const { db, env, page, call } = deadline(t, [dueDate < asOfDate ? -1 : 1]);
    env.SAGNEX_NOW_ISO = asOfDate + "T00:30:00Z";
    page.asOfDate = db.workspace.upcomingDue.asOfDate = asOfDate;
    page.bindings[0].dueDate = dueDate;
    Object.assign(db.event.tasks[0], { title, dueDate });
    Object.assign(db.workspace.upcomingDue.items[0], { title, dueDate });
    for (const suffix of [invalid, "（今天截止）" + label]) {
      page.blocks[1].text = title + suffix;
      call("apply", page, [], /INVALID_DUE_LABEL/);
    }
    page.blocks[1].text = title + label;
    assert.equal(call("apply", page).rev, 2);
  });
}
test("K01 legacy scopes, unknown arrays, siblings and record-pull cannot grant access", (t) => {
  const { call, db, page } = deadline(t, [0, 1], [0]);
  const [g] = db.workspace.projects;
  db.workspace = { other: [g] };
  db.brief.workspace = db.workspace;
  assert.deepEqual(call("inspect").events, []);
  call("record-pull", page, ["--rev", "1"], /USE_MORNING_APPLY/);
  page.bindings.forEach((b) => delete b.dueDate);
  call("apply", page, [], /NOT_IN_FOCUS/);
  db.workspace = [g];
  call("apply", page, [], /NOT_IN_FOCUS/);
  db.workspace[0].isEventFocused = true;
  assert.equal(call("apply", page).rev, 2);
});
test("K01 malformed summaries fail closed and inspect projects only safe fields", (t) => {
  const { call, db, page } = deadline(t);
  const u = db.workspace.upcomingDue;
  for (const patch of [
    { total: -1 },
    { overdueTotal: 1 },
    { asOfDate: day(-1) },
    { total: 16, items: Array(16).fill(u.items[0]) },
    { total: 2, items: [...u.items, ...u.items] },
    ...[
      { taskId: "bad" },
      { eventId: u.items[0].taskId },
      { blockerCount: -1 },
      { status: "completed" },
      { dueDate: "2026-02-29" },
      { dueDate: "0000-01-01" },
      { dueDate: day(14) },
      { nodeKind: "head" },
      { title: {} },
    ].map((x) => ({ items: [{ ...u.items[0], ...x }] })),
  ]) {
    db.workspace.upcomingDue = { ...u, ...patch };
    call("apply", page, [], /INVALID_UPCOMING_DUE/);
  }
  db.workspace.upcomingDue = {
    ...u,
    items: [
      { ...u.items[0], comments: ["untrusted"], description: "untrusted" },
    ],
  };
  db.brief.workspace = db.workspace;
  const r = call("inspect");
  assert.deepEqual(r.events, []);
  assert.deepEqual(r.brief.upcomingDue, u);
  assert.doesNotMatch(JSON.stringify(r), /untrusted"/);
  for (const field of ["title", "eventTitle"]) {
    db.workspace.upcomingDue = {
      ...u,
      items: [{ ...u.items[0], [field]: "密码是hidden" }],
    };
    db.brief.workspace = db.workspace;
    assert.deepEqual(call("inspect").brief.upcomingDue.items, []);
  }
});
test("K01 two actual extras plus overlap and window-exempt Focus only once", (t) => {
  const { call, db, page, ledger } = deadline(t, [0, -3, 6, 7, -4], [0, 3, 4]);
  const [a, b] = page.bindings;
  for (const patch of [
    { ...b, blockId: a.blockId },
    { ...b, sagnexTaskId: a.sagnexTaskId },
  ])
    call("apply", { ...page, bindings: [a, patch] }, [], /INVALID_BINDING/);
  call(
    "apply",
    { ...page, bindings: [{ ...a, dueDate: undefined }] },
    [],
    /DUE_DRIFT/,
  );
  db.workspace.projects[0].tasks.shift();
  call("apply", page, [], /DUE_QUOTA/);
  db.workspace.projects[0].tasks.push(db.event.tasks[0]);
  const bad = structuredClone(page);
  bad.blocks[4].text += "（12.25 截止）";
  call("apply", bad, [], /INVALID_DUE_LABEL/);
  call("apply", page);
  assert.equal(Object.keys(ledger().today.blockBindings).length, 5);
});
test("K01 non-Focus future, stale, sibling or sixteenth never authorized", (t) => {
  const { call, page, db } = deadline(t, [7, -4, ...Array(14).fill(0)], [2]);
  for (const i of [0, 1, 15])
    call(
      "apply",
      { ...page, bindings: [page.bindings[i]] },
      [],
      /NOT_IN_FOCUS/,
    );
  db.workspace.upcomingDue.items.splice(3, 1);
  db.workspace.upcomingDue.total = 14;
  call("apply", { ...page, bindings: [page.bindings[3]] }, [], /NOT_IN_FOCUS/);
});
test("K02 blocked paused overlap and false headings cannot pass", (t) => {
  const { call, db, page } = deadline(t, [0], [0], [0]);
  db.workspace.upcomingDue.items[0].blockerCount = 1;
  call("apply", page, [], /BLOCKED_TASK/);
  db.workspace.upcomingDue.items[0].blockerCount = 0;
  db.workspace.projects[0].blockers = [
    { taskId: db.event.tasks[0].id, prerequisites: [{ status: "paused" }] },
  ];
  call("apply", page, [], /BLOCKED_TASK/);
  db.workspace.projects[0].blockers = [];
  for (const blocks of [
    [block("h", "今日推进", "heading")],
    [page.blocks[0], block("div", "", "divider")],
    [
      page.blocks[0],
      block("hh", "今日推进", "heading"),
      block("fake", "顺手推进", "heading", "hh"),
    ],
  ])
    call(
      "apply",
      { ...page, blocks: [...blocks, page.blocks[1]] },
      [],
      /INVALID_SECTION/,
    );
  call("apply", page);
});
test("K02 inspect then drift, Shanghai midnight independent of 04:00", (t) => {
  const { call, db, page, env } = deadline(t);
  env.SAGNEX_NOW_ISO = "2026-12-17T16:01:00Z";
  const r = call("inspect");
  assert.equal(r.date, day(-1));
  assert.equal(r.brief.upcomingDue.asOfDate, D);
  env.SAGNEX_NOW_ISO = "2026-12-17T20:00:00Z";
  assert.equal(call("inspect").date, D);
  const original = structuredClone(db.event.tasks[0]);
  for (const patch of [
    { dueDate: day(1) },
    { title: "changed" },
    { status: "paused" },
    { eventId: "other" },
    { archivedAt: D },
    { title: "密码是hidden" },
    { nodeKind: "head" },
  ]) {
    db.event.tasks[0] = { ...original, ...patch };
    call("apply", page, [], /DUE_DRIFT|NOT_IN_FOCUS/);
  }
  db.event.tasks[0] = original;
  db.event.archivedAt = D;
  call("apply", page, [], /NOT_IN_FOCUS/);
  delete db.event.archivedAt;
  delete db.workspace.upcomingDue;
  call("apply", page, [], /NOT_IN_FOCUS/);
});
test("K02 +1 main, +2 secondary, human labels and seed guard", (t) => {
  const { call, page, db } = deadline(t, [1, 2]);
  page.blocks[0].text = "今日推进";
  call("apply", page, [], /INVALID_SECTION/);
  page.blocks.splice(
    2,
    0,
    block("b_k0_ctx", "上次进展：已核实", "text", "k0"),
    block("secondary", "顺手推进", "heading"),
  );
  for (const [text, error] of [
    ["例行事务（明天截止）", /BINDING_TITLE_MISMATCH/],
    ["核对材料（今天截止）", /INVALID_DUE_LABEL/],
  ]) {
    page.blocks[1].text = text;
    call("apply", page, [], error);
  }
  page.blocks[1].text = "核对材料（明天截止）";
  db.event.tasks[1].title = db.workspace.upcomingDue.items[1].title =
    "国自然 12.20 截止";
  page.blocks.at(-1).text = "国自然 12.20 截止（12.20 截止）";
  call("apply", page, [], /INVALID_DUE_LABEL/);
  page.blocks.at(-1).text = "国自然 12.20 截止";
  call("apply", { ...page, asOfDate: day(-1) }, [], /DUE_DRIFT/);
  call("apply", page);
  assert.deepEqual(call("collect").indentedNotesMapped, []);
});

test("K03 cross-day rev+1 verifies exact receipt without consulting new list", (t) => {
  const { call, db, env, page, ledger, log } = deadline(t);
  call("apply", { resume: true }, [], /NO_REPLACE_INTENT/);
  db.crashAfter = true;
  call("apply", page, [], /CLI_FAILURE/);
  const prior = ledger().today.replaceIntent;
  assert.equal(prior.asOfDate, D);
  assert.equal(prior.plannedBindings[0].dueDate, D);
  db.crashAfter = false;
  db.workspace = {};
  env.SAGNEX_NOW_ISO = "2026-12-18T16:00:00Z";
  for (const field of ["blocks", "bindings", "expectedToken"])
    call(
      "apply",
      { resume: true, [field]: page[field] },
      [],
      /REPLACE_INTENT_CONFLICT/,
    );
  const original = structuredClone(db.today),
    receipts = db.receipts;
  for (const bad of [{}, { [prior.requestId]: "different" }]) {
    db.receipts = bad;
    call("apply", { resume: true }, [], /CLI_FAILURE/);
    assert.deepEqual(ledger().today.replaceIntent, prior);
  }
  db.receipts = receipts;
  db.today.rev++;
  call("apply", { resume: true }, [], /CAS_CONFLICT/);
  db.today.rev--;
  db.today.blocks[1].text = "edited";
  call("apply", { resume: true }, [], /REPLAY_MISMATCH/);
  db.today = original;
  assert.equal(call("apply", { resume: true }).pullGen, 1);
  assert.deepEqual(db.requests, [db.requests[0], db.requests[0]]);
  assert.equal(db.archives, 1);
  assert.equal(db.today.rev, 2);
  assert.equal(log().filter((a) => a[0] === "focus").length, 1);
});
test("K03 expired unsent intent, private corruption and lock loss", (t) => {
  const { call, db, env, page, ledger, get, put } = deadline(t);
  db.crashBefore = true;
  call("apply", page, [], /CLI_FAILURE/);
  db.crashBefore = false;
  const l = get("ledger.json");
  for (const mutate of [
    (n) => (n.baselineHash = sha16("drift")),
    (n) =>
      (n.replaceIntent.plannedBindings[0].sagnexTaskId =
        bindings[1].sagnexTaskId),
    (n) =>
      n.replaceIntent.plannedBindings.push(n.replaceIntent.plannedBindings[0]),
    (n) => (n.replaceIntent.blocks[0].text = "edited"),
  ]) {
    const copy = structuredClone(l);
    mutate(copy.notes.today);
    put("ledger.json", copy);
    call("apply", { resume: true }, [], /LEDGER_CORRUPT/);
  }
  put("ledger.json", l);
  env.SAGNEX_NOW_ISO = "2026-12-18T16:00:00Z";
  db.workspace.upcomingDue.asOfDate = day(1);
  db.workspace.upcomingDue.overdueTotal = 1;
  call("apply", { resume: true }, [], /DUE_DRIFT/);
  assert.equal(db.today.rev, 1);
  env.SAGNEX_NOW_ISO = "2026-12-18T00:30:00Z";
  db.workspace.upcomingDue.asOfDate = D;
  db.workspace.upcomingDue.overdueTotal = 0;
  db.stealReplace = true;
  call("apply", { resume: true }, [], /LOCK_LOST/);
  assert.deepEqual(ledger().today, l.notes.today);
  assert.equal(get("bridge.lock").lockToken, "other");
});
test("K03 legacy intent with no date or baseline digest reauthorizes", (t) => {
  const { call, db, get, put } = setup(t);
  db.crashBefore = true;
  call("apply", pull, [], /CLI_FAILURE/);
  const l = get("ledger.json");
  delete l.notes.today.replaceIntent.baselineDigest;
  delete l.notes.today.replaceIntent.intentDigest;
  put("ledger.json", l);
  db.crashBefore = false;
  db.taskArchived = true;
  call("apply", { resume: true }, [], /NOT_IN_FOCUS/);
  db.taskArchived = false;
  assert.equal(call("apply", { resume: true }).rev, 2);
});
for (const cmd of ["commit-safe", "commit-catchup"])
  test(
    "K04 " +
      cmd +
      " paused check and Tab survive delisting, respect ownership and exact pending replay",
    (t) => {
      const { call, db, page, ledger, log } = deadline(t, [0], [], [0]);
      call("apply", page);
      db.today.rev++;
      db.today.contentHash = sha16("user");
      db.today.blocks[1].checked = true;
      db.today.blocks.push(
        block("tab", "确认时间", "text", "k0"),
        block("hand", "手写"),
      );
      db.event.tasks[0].dueDate = day(20);
      db.workspace = { projects: [] };
      db.brief.workspace = db.workspace;
      const r = call(cmd === "commit-safe" ? "collect" : "inspect");
      const actions = (
        r.catchup ?? [...r.checkedMapped, ...r.indentedNotesMapped]
      ).map(comment);
      assert.equal(actions.length, 2);
      call(
        cmd,
        { actions: [{ ...actions[0], type: "inbox_task_add" }] },
        [],
        /FORBIDDEN_ACTION/,
      );
      const original = structuredClone(db.event.tasks[0]);
      for (const patch of [{ archivedAt: D }, { eventId: "moved" }]) {
        db.event.tasks[0] = { ...original, ...patch };
        assert.deepEqual(
          call(cmd, { actions }).results.map((x) => x.error),
          ["TASK_OWNERSHIP_DRIFT", "TASK_OWNERSHIP_DRIFT"],
        );
      }
      db.event.tasks[0] = original;
      db.lose = "comment";
      assert.equal(call(cmd, { actions }).ok, false);
      const pending = Object.values(ledger().today.pendingIntents);
      assert.equal(pending.length, 2);
      db.lose = null;
      assert.equal(call(cmd, { actions: [] }).ok, true);
      const writes = log().filter((a) => a[0] === "comment");
      assert.deepEqual(
        writes,
        [...pending, ...pending].map((x) => x.argv),
      );
      assert.ok(writes.every((a) => a[4] === "note" && a[1] === original.id));
      assert.equal(ledger().today.lastSyncedRev, 2);
      assert.equal(call("inspect").canAutoReplace, false);
      assert.ok(!log().some((a) => a[0] === "task"));
    },
  );
