import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import net from "node:net";
import path from "node:path";
import os from "node:os";
import { once } from "node:events";
import { spawn, spawnSync } from "node:child_process";
import { isolatedEnv, mock } from "./bridge-fixture.mjs";

async function startApi(script, cwd, env, t) {
  const socket = net.createServer();
  const host = "127.0.0.1";
  socket.listen({ host, port: 0, exclusive: true });
  await once(socket, "listening");
  const { port } = socket.address();
  const url = "http://" + host + ":" + port;
  await new Promise((resolve) => socket.close(resolve));
  const child = spawn(process.execPath, [script], {
    cwd,
    env: { ...env, SAGNEX_API_HOST: host, SAGNEX_API_PORT: String(port) },
    windowsHide: true,
    stdio: ["ignore", "pipe", "ignore"],
  });
  t.after(async () => {
    if (child.pid && child.exitCode === null && child.signalCode === null) {
      const stopped = once(child, "exit");
      child.kill("SIGKILL");
      await stopped;
    }
  });
  // Never probe an existing process if the port was taken in the meantime.
  await new Promise((resolve, reject) => {
    const timer = setTimeout(
      () => reject(Error("Isolated API startup timed out")),
      20000,
    );
    let output = "";
    child.once("error", () => {
      clearTimeout(timer);
      reject(Error("API spawn failed"));
    });
    child.once("exit", () => {
      clearTimeout(timer);
      reject(Error("Isolated API exited"));
    });
    child.stdout.on("data", (chunk) => {
      output += chunk;
      if (
        output.includes("Sagnex API: " + url + "\n") ||
        output.includes("Sagnex API: " + url + "\r\n")
      ) {
        clearTimeout(timer);
        resolve();
      }
    });
  });
  env.SAGNEX_URL = url;
  return async (route, body, method = body ? "POST" : "GET") => {
    assert.equal(child.exitCode, null);
    const res = await fetch(url + "/api/" + route, {
      method,
      redirect: "error",
      headers: body ? { "content-type": "application/json" } : {},
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(10000),
    });
    assert.ok(res.ok, method + " " + route + " returned " + res.status);
    return res.json();
  };
}

test("K04 isolated built Sagnex API and CLI, simulated Slip receipt and note round trip", async (t) => {
  const input = process.env.SAGNEX_TEST_WORKTREE;
  assert.ok(
    input && path.isAbsolute(input),
    "SAGNEX_TEST_WORKTREE must name an absolute isolated built worktree",
  );
  const root = fs.realpathSync(input);
  assert.ok(
    fs.statSync(path.join(root, ".git")).isFile(),
    "A linked worktree is required",
  );
  function artifact(rel) {
    const file = fs.realpathSync(path.join(root, rel));
    assert.ok(
      file.startsWith(root + path.sep) && fs.statSync(file).isFile(),
      "Missing or external build: " + rel,
    );
    return file;
  }
  const server = artifact("apps/api/dist/server.js"),
    cli = artifact("packages/cli/dist/index.js");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "bridge-due-"));
  const file = (name) => path.join(dir, name);
  const env = {
    ...isolatedEnv(dir),
    SAGNEX_DATABASE_PATH: file("test.sqlite"),
    SAGNEX_DATA_DIR: dir,
    SAGNEX_BACKUP_DIR: file("backup"),
    SAGNEX_CONFIG: file("empty.json"),
    SAGNEX_CLI_PATH: cli,
    SAGNEX_SLIP_CLI_PATH: file("slip.mjs"),
    SAGNEX_SLIP_LEDGER_PATH: file("ledger.json"),
    SAGNEX_SLIP_PAYLOAD_DIR: file("payloads"),
  };
  fs.mkdirSync(env.SAGNEX_SLIP_PAYLOAD_DIR);
  fs.writeFileSync(env.SAGNEX_SLIP_CLI_PATH, mock);
  // Register cleanup after the server shutdown hook (node:test runs hooks FIFO).
  let api;
  try {
    api = await startApi(server, dir, env, t);
  } finally {
    t.after(() =>
      fs.rmSync(dir, { recursive: true, force: true, maxRetries: 5 }),
    );
  }
  assert.equal((await api("health")).version, 13);
  const inbox = await api("events", { title: "Temporary inbox" });
  env.SAGNEX_INBOX_EVENT_ID = inbox.id;
  assert.ok(inbox.id);
  const asOfDate = (await api("focus")).upcomingDue.asOfDate;
  const tasks = [];
  for (const title of ["整理校验报告", "确认复查时间"]) {
    const event = await api("events", { title: title + "所属事件" });
    tasks.push(
      await api("events/" + event.id + "/tasks", { title, dueDate: asOfDate }),
    );
  }
  const [one, two] = tasks;
  await api("focus", { target: { type: "task", taskId: one.id } }, "PUT");
  const comments = (x) => "tasks/" + x.id + "/comments";
  await api(comments(one), { content: "已完成初稿", kind: "note" });
  await api(comments(two), { content: "已预约", kind: "note" });
  function run(script, args, p) {
    const result = spawnSync(process.execPath, [script, ...args], {
      env,
      cwd: dir,
      input: JSON.stringify(p),
      encoding: "utf8",
      timeout: 60000,
      windowsHide: true,
    });
    assert.equal(result.status, 0, "Isolated command failed: " + args[0]);
    return JSON.parse(result.stdout);
  }
  const morning = (cmd, p) =>
    run(path.join(import.meta.dirname, "morning-pull.mjs"), [cmd], p);
  const evening = (cmd, p) =>
    run(path.join(import.meta.dirname, "evening-push.mjs"), [cmd], p);
  const doc = (id) => ({
    id,
    rev: 1,
    casToken: "test",
    contentHash: "bbbbbbbbbbbbbbbb",
    blocks: [],
    updatedAt: new Date().toISOString(),
  });
  fs.writeFileSync(
    file("db"),
    JSON.stringify({ today: doc("today"), scratch: doc("scratch") }),
  );
  const state = morning("inspect");
  assert.ok(state.canAutoReplace);
  assert.deepEqual(
    state.events.map((e) => e.id),
    [one.eventId],
  );
  assert.equal(state.events[0].tasks[0].id, one.id);
  const focusTask = state.events[0].tasks[0];
  assert.equal(focusTask.historicalOnly, false);
  assert.equal(focusTask.latestComment.content, "已完成初稿");
  assert.equal(focusTask.latestComment.kind, "note");
  const progress = state.latestProgress.find((x) => x.taskId === one.id);
  assert.equal(progress.historicalOnly, false);
  assert.deepEqual(progress.latest, focusTask.latestComment);
  assert.deepEqual(
    state.brief.upcomingDue,
    run(cli, ["focus", "list"]).upcomingDue,
  );
  assert.equal(state.brief.upcomingDue.total, 2);
  const latest = run(cli, ["task", "comments", two.id]);
  assert.equal(latest[0].taskId, two.id);
  assert.equal(latest[0].content, "已预约");
  const blocks = [
    { id: "h", type: "heading", text: "今日推进" },
    ...tasks.flatMap((x, i) => [
      {
        id: "b_" + i,
        type: "check",
        text: x.title + "（今天截止）",
      },
      {
        id: "b_" + i + "_ctx",
        type: "text",
        indent: 1,
        parentId: "b_" + i,
        text:
          "上次进展：" +
          (i === 0 ? focusTask.latestComment.content : latest[0].content),
      },
    ]),
  ];
  const bindings = tasks.map((x, i) => ({
    blockId: "b_" + i,
    sagnexEventId: x.eventId,
    sagnexTaskId: x.id,
    dueDate: x.dueDate,
  }));
  assert.equal(
    morning("apply", {
      expectedRev: state.expectedRev,
      expectedToken: state.expectedToken,
      asOfDate,
      blocks,
      bindings,
    }).rev,
    2,
  );
  const db = JSON.parse(fs.readFileSync(file("db")));
  assert.equal(db.archives, 1);
  db.today.blocks[1].checked = true;
  db.today.blocks.push({
    id: "memo",
    indent: 1,
    type: "text",
    text: "时间已核实",
    parentId: "b_1",
  });
  db.today.rev++;
  db.today.contentHash = "cccccccccccccccc";
  db.today.casToken = "edited";
  fs.writeFileSync(file("db"), JSON.stringify(db));
  const r = evening("collect");
  assert.equal(r.checkedMapped.length, 1);
  assert.equal(r.indentedNotesMapped.length, 1);
  const actions = [...r.checkedMapped, ...r.indentedNotesMapped].map(
    ({ noteId, blockId, dedupeKey, sagnexTaskId, content }) => ({
      noteId,
      blockId,
      dedupeKey,
      sagnexTaskId,
      content,
      type: "comment_note",
    }),
  );
  assert.deepEqual(
    actions.map((a) => a.sagnexTaskId),
    tasks.map((x) => x.id),
  );
  for (let i = 0; i < 2; i++) assert.ok(evening("commit-safe", { actions }).ok);
  for (const [i, x] of tasks.entries()) {
    const notes = await api(comments(x));
    assert.equal(notes.length, 2);
    assert.equal(notes[1].content, i === 0 ? "已完成初稿" : "已预约");
    assert.equal(notes[0].kind, "note");
    assert.equal(notes[0].content, actions[i].content);
    assert.equal(notes[0].taskId, x.id);
    const current = (await api("events/" + x.eventId)).tasks.find(
      (t) => t.id === x.id,
    );
    assert.equal(current.status, x.status);
    assert.equal(current.dueDate, asOfDate);
  }
  assert.deepEqual((await api("events/" + inbox.id)).tasks, []);
});
