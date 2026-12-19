#!/usr/bin/env node
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import {
  run,
  validDate,
  baselineDigest,
  intentDigest,
  input,
  check,
  isUUID,
  sha16,
  isSensitiveText,
  bind,
  canonical,
  assertCleanSlipBlocks,
  now,
  snapshot,
  saveLedger,
} from "./bridge-ledger.mjs";
import { scan, commit, sag, notice, pending, replace } from "./bridge-core.mjs";

function inspect(plan) {
  const { d, n, result } = plan;
  const date = new Date(Date.parse(now()) + 4 * 3600000)
    .toISOString()
    .slice(0, 10);
  const emptyFirstPage =
    !n.lastSyncedRev &&
    !n.baselineHash &&
    !n.baselineBlocks.length &&
    !d.blocks.some((b) => b.text.trim());
  const cutoff = Date.parse(date + "T04:00:00+08:00");
  // A semantic diff does not include reordering. A newer post-cutoff
  // revision without a baseline must wait for an evening review.
  const verifiedLegacy =
    !n.baselineHash &&
    n.lastSyncedRev > 0 &&
    (n.lastSyncedRev === d.rev || Date.parse(d.updatedAt) < cutoff) &&
    plan.unchangedDiff &&
    !plan.items.length &&
    !result.sensitiveSkipped.length;
  const changed = !(
    emptyFirstPage ||
    verifiedLegacy ||
    (n.baselineHash && n.baselineHash === d.contentHash)
  );
  const needsCatchup =
    !plan.hashDrift &&
    !n.replaceIntent &&
    changed &&
    Date.parse(d.updatedAt) < cutoff;
  const hasUnmappedLocalEdits =
    changed &&
    !!(result.unmappedToday.length || result.sensitiveSkipped.length);
  const canAutoReplace =
    !plan.hashDrift && !changed && !pending(n) && !n.replaceIntent;
  return {
    date,
    expectedRev: d.rev,
    expectedToken: d.casToken,
    canAutoReplace,
    needsCatchup,
    hasUnmappedLocalEdits,
    replacePending: !!n.replaceIntent,
    hashDrift: plan.hashDrift,
    pendingIntentKeys: Object.keys(n.pendingIntents),
    reason: plan.hashDrift
      ? "BASELINE_HASH_DRIFT"
      : n.replaceIntent
        ? "REPLACE_PENDING"
        : changed
          ? needsCatchup
            ? "CATCHUP_REQUIRED"
            : "MORNING_LOCAL_EDITS"
          : pending(n)
            ? "PENDING_INTENTS"
            : null,
    catchup: needsCatchup
      ? [...result.checkedMapped, ...result.indentedNotesMapped]
      : [],
    sensitiveSkipped: result.sensitiveSkipped,
  };
}

const shanghaiDay = () =>
  new Date(Date.parse(now()) + 8 * 3600000).toISOString().slice(0, 10);
const delta = (day, asOf) =>
  (Date.parse(day + "T00:00:00Z") - Date.parse(asOf + "T00:00:00Z")) / 86400000;
const safeTitle = (s) =>
  typeof s === "string" && !!s.trim() && !isSensitiveText(s);
const live = (x) => x && !x.archivedAt && !x.archived;
const count = (n) => Number.isSafeInteger(n) && n >= 0;
function upcoming(workspace) {
  if (!Object.hasOwn(workspace, "upcomingDue")) return;
  const u = workspace.upcomingDue;
  const valid = (ok) => check(ok, "INVALID_UPCOMING_DUE");
  valid(
    u &&
      validDate(u.asOfDate) &&
      u.asOfDate === shanghaiDay() &&
      count(u.total) &&
      count(u.overdueTotal) &&
      u.overdueTotal <= u.total &&
      Array.isArray(u.items) &&
      u.items.length === Math.min(15, u.total),
  );
  const ids = new Set(),
    events = new Map();
  let overdue = 0;
  const items = u.items.map((row) => {
    valid(row && live(row) && (row.nodeKind ?? "task") === "task");
    const {
      taskId,
      eventId,
      title,
      eventTitle,
      dueDate,
      status,
      blockerCount,
    } = row;
    valid(
      isUUID(taskId) &&
        isUUID(eventId) &&
        !ids.has(taskId.toLowerCase()) &&
        typeof title === "string" &&
        title.trim() &&
        typeof eventTitle === "string" &&
        eventTitle.trim() &&
        (!events.has(eventId) || events.get(eventId) === eventTitle) &&
        validDate(dueDate) &&
        delta(dueDate, u.asOfDate) <= 13 &&
        ["not_started", "in_progress", "paused"].includes(status) &&
        count(blockerCount),
    );
    ids.add(taskId.toLowerCase());
    events.set(eventId, eventTitle);
    if (dueDate < u.asOfDate) overdue++;
    return {
      taskId,
      eventId,
      title,
      eventTitle,
      dueDate,
      status,
      blockerCount,
    };
  });
  valid(
    [...events.keys()].every((id) => !ids.has(id.toLowerCase())) &&
      overdue <= u.overdueTotal &&
      u.overdueTotal - overdue <= u.total - items.length,
  );
  return {
    asOfDate: u.asOfDate,
    total: u.total,
    overdueTotal: u.overdueTotal,
    items: items.filter((i) => safeTitle(i.title) && safeTitle(i.eventTitle)),
  };
}
function blocked(groups, id) {
  return groups.some((g) =>
    (g.blockers ?? []).some(
      (b) =>
        b.taskId === id &&
        (!Array.isArray(b.prerequisites) ||
          b.prerequisites.some((t) => t.status !== "completed")),
    ),
  );
}
function focusData(workspace, extra = []) {
  const due = upcoming(workspace);
  const cards = Array.isArray(workspace)
    ? workspace
    : ["projects", "domainsAndCollections", "practices"].flatMap((k) =>
        Array.isArray(workspace[k]) ? workspace[k] : [],
      );
  const groupsById = new Map(),
    shown = new Map(),
    events = [];
  for (const g of cards) {
    const id = g?.event?.id ?? g?.eventId ?? g?.id;
    if (!isUUID(id) || !live(g) || (g.event && !live(g.event))) continue;
    if (!groupsById.has(id)) groupsById.set(id, []);
    groupsById.get(id).push(g);
  }
  for (const id of new Set([...groupsById.keys(), ...extra])) {
    const e = sag("show", id);
    check(e.id === id, "FOCUS_MISMATCH");
    if (!live(e) || !safeTitle(e.title)) continue;
    const groups = groupsById.get(id) ?? [];
    const all = (e.tasks ?? []).filter(
      (t) => live(t) && t.eventId === id && isUUID(t.id) && safeTitle(t.title),
    );
    shown.set(id, { ...e, tasks: all });
    if (!groups.length) continue;
    const tasks = all.filter((t) =>
      groups.some((g) => {
        const scope = g.isEventFocused ?? g.event?.isEventFocused;
        return (
          scope === true ||
          (scope === false &&
            Array.isArray(g.tasks) &&
            g.tasks.some((x) => live(x) && x.id === t.id && x.eventId === id))
        );
      }),
    );
    events.push({ ...e, tasks });
  }
  return { groupsById, events, shown, due };
}

function latestComment(task, groups) {
  const comments = groups.flatMap((group) => [
    ...(group.latestComments ?? []),
    ...(group.event?.previewLatestComments ?? []),
    ...(group.tasks?.find((t) => t.id === task.id)?.comments ?? []),
  ]);
  comments.push(...(task.comments ?? []));
  const newest = comments
    .filter(
      (c) =>
        c?.taskId === task.id &&
        typeof c.content === "string" &&
        c.content.trim() &&
        !isSensitiveText(c.content) &&
        Number.isFinite(Date.parse(c.createdAt)),
    )
    .sort((a, b) => Date.parse(b.createdAt) - Date.parse(a.createdAt))[0];
  if (!newest) return {};
  const { content, createdAt, kind } = newest;
  // Group and event previews can carry independent copies of one record.
  const sameRecord = (c) =>
    c === newest ||
    (typeof newest.id === "string" &&
      newest.id.trim() &&
      c.id === newest.id &&
      c.content === content &&
      c.createdAt === createdAt &&
      c.kind === kind);
  const unreliable = comments.some(
    (c) =>
      c?.taskId === task.id &&
      !sameRecord(c) &&
      (!Number.isFinite(Date.parse(c.createdAt)) ||
        Date.parse(c.createdAt) >= Date.parse(createdAt)),
  );
  return {
    latestComment: { content, createdAt, kind },
    historicalOnly: unreliable,
  };
}

function compactEvents({ events, groupsById }) {
  return events.map(({ id, title, kind, priority, tasks }) => {
    const groups = groupsById.get(id);
    return {
      id,
      title,
      kind,
      priority,
      isEventFocused: groups.some(
        (g) => (g.isEventFocused ?? g.event?.isEventFocused) === true,
      ),
      tasks: tasks.map((task) => ({
        id: task.id,
        title: task.title,
        status: task.status,
        nodeKind: task.nodeKind,
        blocked: blocked(groups, task.id),
        latestComment: null,
        ...latestComment(task, groups),
      })),
    };
  });
}

function compactBrief(
  { mode, readyTasks = [], workspace = {} },
  { due, events },
) {
  const {
    inboxPendingCount,
    stalledProjectCount,
    readyToArchiveProjectCount,
    activeUnfocusedCount,
  } = workspace;
  return {
    mode,
    inboxPendingCount,
    stalledProjectCount,
    readyToArchiveProjectCount,
    activeUnfocusedCount,
    upcomingDue: due,
    readyTasks: readyTasks
      .filter(
        (t) =>
          safeTitle(t.title) &&
          events.some(
            (e) => e.id === t.eventId && e.tasks.some((x) => x.id === t.id),
          ),
      )
      .map(({ id, eventId, title, status, nodeKind }) => ({
        id,
        eventId,
        title,
        status,
        nodeKind,
      })),
  };
}
// Compare words after Unicode normalization so punctuation and spacing on
// paper do not have to match Sagnex. A shared event label cannot override
// another task's complete title.
const titleKey = (text) =>
  text
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]/gu, "");
function checkTitle(text, event, task, events, strict = false) {
  const line = titleKey(text),
    own = titleKey(task.title),
    label = titleKey(event.title);
  const prefix = (key) => Array.from(key).slice(0, 8).join("");
  const matches = (key) => key && line.includes(prefix(key));
  const fullMatch = line.includes(own);
  const conflict = events.some((e) =>
    e.tasks.some((t) => {
      if (t.id === task.id || typeof t.title !== "string") return false;
      const other = titleKey(t.title);
      if (!other) return false;
      if (line.includes(other)) return !(fullMatch && own.includes(other));
      return !fullMatch && prefix(own) === prefix(other);
    }),
  );
  check(
    own && !conflict && (matches(own) || (!strict && matches(label))),
    "BINDING_TITLE_MISMATCH",
  );
}

function section(blocks, index) {
  for (let i = index - 1; i >= 0; i--) {
    const b = blocks[i];
    if (b.indent) continue;
    if (b.type === "divider") break;
    if (b.type === "heading") return b.text.trim();
  }
}
function paperTitle(text, task, days, asOfDate) {
  const tail = /[（(]([^()（）]*(?:截止|原定|已过期)[^()（）]*)[）)]\s*$/u;
  const match = text.match(tail);
  if (!match) return text;
  const originalTail = (line, suffix) =>
    task.title.endsWith(suffix[0]) &&
    line.endsWith(task.title) &&
    !tail.test(line.slice(0, suffix.index));
  if (originalTail(text, match)) return text;
  check(days !== undefined, "INVALID_DUE_LABEL");
  const [year, month, day] = task.dueDate.split("-").map(Number);
  const cross = year !== Number(asOfDate.slice(0, 4));
  const date = (cross ? year + "." : "") + month + "." + day;
  const named = new RegExp(
    "(?:^|\\D)" +
      (cross ? year + "[年./-]" : "") +
      "0?" +
      month +
      "[月./-]0?" +
      day +
      "(?!\\d)",
  ).test(task.title);
  const labels = [];
  if (!named) labels.push(days < 0 ? "原定 " + date : date + " 截止");
  if (days < 0 && named) labels.push("已过期");
  if (days === 0) labels.push("今天截止");
  if (days === 1) labels.push("明天截止");
  const body = text.slice(0, match.index);
  const previous = body.match(tail);
  check(
    labels.includes(match[1]) && (!previous || originalTail(body, previous)),
    "INVALID_DUE_LABEL",
  );
  return body;
}
function authoritative(bindings, blocks, asOfDate) {
  check(
    Array.isArray(bindings) &&
      bindings.every(
        (b) =>
          b &&
          isUUID(b.sagnexEventId) &&
          isUUID(b.sagnexTaskId) &&
          blocks.some(
            (x) => x.id === b.blockId && x.type === "check" && !x.indent,
          ),
      ) &&
      new Set(bindings.map((b) => b.blockId)).size === bindings.length &&
      new Set(bindings.map((b) => b.sagnexTaskId.toLowerCase())).size ===
        bindings.length,
    "INVALID_BINDING",
  );
  const workspace = sag("focus", "list");
  const { events, groupsById, shown, due } = focusData(
    workspace,
    bindings.map((b) => b.sagnexEventId),
  );
  const candidates = [...shown.values()];
  if (due)
    candidates.push({
      tasks: due.items.map((i) => ({ id: i.taskId, title: i.title })),
    });
  let extras = 0;
  return bindings.map(({ blockId, sagnexEventId, sagnexTaskId, dueDate }) => {
    const e = shown.get(sagnexEventId);
    const hits = e?.tasks.filter((t) => t.id === sagnexTaskId);
    check(hits?.length === 1, "NOT_IN_FOCUS");
    const t = hits[0];
    const focused = events.some(
      (g) => g.id === e.id && g.tasks.some((x) => x.id === t.id),
    );
    const item = due?.items.find((i) => i.taskId === t.id);
    // A filtered or conflicting row cannot fall back to a broader Focus grant.
    if (
      workspace.upcomingDue?.items.some(
        (i) => i.taskId.toLowerCase() === t.id.toLowerCase(),
      )
    )
      check(item, "DUE_DRIFT");
    if (item)
      check(
        item.eventId === e.id &&
          item.title === t.title &&
          item.eventTitle === e.title &&
          item.status === t.status &&
          item.dueDate === t.dueDate &&
          (t.nodeKind ?? "task") === "task",
        "DUE_DRIFT",
      );
    check(
      !item?.blockerCount && !blocked(groupsById.get(e.id) ?? [], t.id),
      "BLOCKED_TASK",
    );
    const days = item && delta(item.dueDate, due.asOfDate);
    const eligible = days >= -3 && days <= 6;
    check(focused || eligible, "NOT_IN_FOCUS");
    if (!focused) check(++extras <= 2, "DUE_QUOTA");
    check(
      eligible
        ? dueDate === item.dueDate &&
            asOfDate === due.asOfDate &&
            asOfDate === shanghaiDay()
        : dueDate === undefined,
      "DUE_DRIFT",
    );
    const index = blocks.findIndex((x) => x.id === blockId),
      line = blocks[index].text;
    const heading = section(blocks, index);
    if (eligible)
      check(
        heading === "今日推进" || heading === "顺手推进",
        "INVALID_SECTION",
      );
    if (t.status === "paused" || (!focused && days >= 2))
      check(heading === "顺手推进", "INVALID_SECTION");
    if (t.status === "paused")
      check(
        /检查|确认|复查|核对/.test(line) &&
          !/自动恢复|继续推进|恢复执行/.test(line),
        "INVALID_PAUSED_ACTION",
      );
    if (heading === "顺手推进")
      check(!blocks.some((b) => b.parentId === blockId), "INVALID_CONTEXT");
    if (eligible && heading === "今日推进") {
      const children = blocks.filter((x) => x.parentId === blockId);
      check(
        children.length === 0 ||
          (children.length === 1 &&
            children[0] === blocks[index + 1] &&
            children[0].type === "text" &&
            /^b_.+_ctx$/.test(children[0].id) &&
            /^上次进展：\S/u.test(children[0].text) &&
            !/[\r\n]|暂无进展/.test(children[0].text)),
        "INVALID_CONTEXT",
      );
    }
    const body = paperTitle(line, t, eligible ? days : undefined, asOfDate);
    checkTitle(body, e, t, candidates, eligible);
    return {
      blockId,
      sagnexEventId,
      sagnexTaskId,
      sagnexEventTitle: e.title,
      sagnexTaskTitle: t.title,
      ...(eligible ? { dueDate } : {}),
    };
  });
}

function normalizePlan(blocks) {
  const clean = canonical(blocks);
  let parent = null;
  for (const [i, b] of clean.entries()) {
    const expected = b.indent ? parent : null;
    check(
      blocks[i].parentId === undefined || b.parentId === expected,
      "INVALID_PARENT",
    );
    b.parentId = expected;
    if (!b.indent) parent = b.type === "divider" ? null : b.id;
  }
  return clean;
}
run((l, cmd) => {
  const plan = scan(l, "today", true),
    state = inspect(plan);
  if (cmd === "inspect") {
    // Recovery must remain discoverable even when today's producer is unavailable.
    if (state.replacePending) return { ...state, untrustedDataNotice: notice };
    const raw = sag("brief");
    const data = focusData(raw.workspace ?? sag("focus", "list"));
    const events = compactEvents(data),
      brief = compactBrief(raw, data);
    const latestProgress = events.flatMap((e) =>
      (e.tasks || []).map((t) => ({
        eventId: e.id,
        taskId: t.id,
        latest: t.latestComment,
        historicalOnly: t.historicalOnly,
      })),
    );
    const pendingProposals = Object.values(l.notes)
      .flatMap((n) => Object.values(n.proposedKeys))
      .filter((p) => p.status === "pending").length;
    return {
      ...state,
      brief,
      events,
      latestProgress,
      pendingProposals,
      untrustedDataNotice: notice,
    };
  }
  check(!plan.hashDrift, "BASELINE_HASH_DRIFT");
  const p = input();
  if (cmd === "commit-catchup") {
    check(
      state.needsCatchup ||
        (!plan.n.replaceIntent &&
          pending(plan.n) &&
          Array.isArray(p.actions) &&
          p.actions.every((a) =>
            Object.hasOwn(plan.n.pendingIntents, a.dedupeKey),
          )),
      "CATCHUP_NOT_ALLOWED",
    );
    const result = commit(
      l,
      { today: plan },
      {
        actions: p.actions,
        advanceTodayRev:
          state.needsCatchup &&
          !state.hasUnmappedLocalEdits &&
          (plan.items.length > 0 || !!plan.unchangedDiff),
      },
    );
    return { ...result, ...inspect(plan) };
  }
  check(cmd === "apply");

  const { n, d } = plan,
    prior = n.replaceIntent;
  const resume = p.resume === true;
  check(!resume || prior, "NO_REPLACE_INTENT");
  check(
    !prior || (resume && Object.keys(p).length === 1),
    "REPLACE_INTENT_CONFLICT",
  );
  const { expectedRev, expectedToken, blocks, bindings, asOfDate } = resume
    ? { ...prior, bindings: prior.plannedBindings }
    : p;
  const applied = prior && d.rev === prior.expectedRev + 1;
  check(
    applied ||
      (expectedRev === d.rev && expectedToken && expectedToken === d.casToken),
    "CAS_CONFLICT",
  );
  check((prior || state.canAutoReplace) && !pending(n), "LOCAL_EDITS");
  const clean = normalizePlan(blocks);
  check(
    clean.some((b) => b.text.trim()),
    "EMPTY_PAPER",
  );
  assertCleanSlipBlocks(clean);
  const plannedBlocksHash = sha16(JSON.stringify(clean));
  if (applied)
    check(
      JSON.stringify(d.blocks) === JSON.stringify(clean) && d.contentHash,
      "REPLAY_MISMATCH",
    );
  const plannedBindings = applied
    ? prior.plannedBindings
    : authoritative(bindings, clean, asOfDate);
  const requestId =
    prior?.requestId || "morning-pull-" + state.date + "-r" + expectedRev;
  if (prior) {
    check(
      expectedRev === prior.expectedRev &&
        expectedToken === prior.expectedToken &&
        plannedBlocksHash === prior.plannedBlocksHash &&
        JSON.stringify(clean) === JSON.stringify(prior.blocks) &&
        JSON.stringify(plannedBindings) ===
          JSON.stringify(prior.plannedBindings),
      "REPLACE_INTENT_CONFLICT",
    );
  } else {
    n.replaceIntent = {
      expectedRev,
      expectedToken,
      requestId,
      plannedBlocksHash,
      plannedBindings,
      blocks: clean,
      baselineDigest: baselineDigest(n),
      ...(plannedBindings.some((b) => b.dueDate) ? { asOfDate } : {}),
    };
    n.replaceIntent.intentDigest = intentDigest(n.replaceIntent);
    saveLedger(l);
  }
  // Even matching text at rev+1 needs Slip's receipt. The original stale
  // CAS prevents an unreceipted request from claiming somebody else's page.
  let doc;
  {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "bridge-")),
      file = path.join(dir, "replace.json");
    try {
      fs.writeFileSync(
        file,
        JSON.stringify({
          noteId: "today",
          expectedRev,
          expectedToken,
          blocks: clean,
          archivePrevious: true,
          requestId,
        }),
        { mode: 0o600 },
      );
      if (!applied && n.replaceIntent.asOfDate)
        check(n.replaceIntent.asOfDate === shanghaiDay(), "DUE_DRIFT");
      doc = replace(file);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
  check(
    (doc.id ?? doc.noteId) === "today" &&
      doc.rev === expectedRev + 1 &&
      typeof doc.contentHash === "string" &&
      doc.contentHash.trim() &&
      (!applied || doc.contentHash === d.contentHash) &&
      JSON.stringify(canonical(doc.blocks)) === JSON.stringify(clean),
    "REPLAY_MISMATCH",
  );
  n.blockBindings = {};
  bind(n, plannedBindings);
  snapshot(n, doc);
  n.lastPulledAt = now();
  n.pullGen++;
  n.replaceIntent = null;
  saveLedger(l);
  return { ok: true, rev: doc.rev, requestId, pullGen: n.pullGen };
});
