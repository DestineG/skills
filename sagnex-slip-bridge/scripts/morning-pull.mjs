#!/usr/bin/env node
import fs from "node:fs";
import path from "node:path";
import os from "node:os";
import {
  run,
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
function focusData() {
  const focus = sag("focus", "list");
  const cards = Array.isArray(focus)
    ? focus
    : Object.values(focus).filter(Array.isArray).flat();
  const ids = new Set(
    cards.map((c) => c.event?.id || c.eventId || c.id).filter(isUUID),
  );
  const groupsById = new Map();
  const events = Array.from(ids, (id) => {
    const e = sag("show", id);
    check(e.id === id, "FOCUS_MISMATCH");
    // The installed CLI nests the scope on event. An explicit group flag takes precedence.
    const groups = cards.filter(
      (c) => (c.event?.id || c.eventId || c.id) === id,
    );
    groupsById.set(id, groups);
    const tasks = (e.tasks || []).filter(
      (t) =>
        t.eventId === id &&
        isUUID(t.id) &&
        !t.archivedAt &&
        !t.archived &&
        groups.some((g) => {
          const scope = g.isEventFocused ?? g.event?.isEventFocused;
          return (
            scope === true ||
            (scope === false &&
              Array.isArray(g.tasks) &&
              g.tasks.some((x) => x.id === t.id && x.eventId === id))
          );
        }),
    );
    return { ...e, tasks };
  });
  return { groupsById, events };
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
  if (!newest) return null;
  const { content, createdAt, kind } = newest;
  return { content, createdAt, kind };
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
        latestComment: latestComment(task, groups),
      })),
    };
  });
}

function compactBrief({ mode, readyTasks = [], workspace = {} }) {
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
    readyTasks: readyTasks.map(({ id, eventId, title, status, nodeKind }) => ({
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
function checkTitle(text, event, task, events) {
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
    own && !conflict && (matches(own) || matches(label)),
    "BINDING_TITLE_MISMATCH",
  );
}
function authoritative(bindings, blocks) {
  const { events } = focusData();
  check(
    Array.isArray(bindings) &&
      new Set(bindings.map((b) => b.blockId)).size === bindings.length,
    "INVALID_BINDING",
  );
  return bindings.map(({ blockId, sagnexEventId, sagnexTaskId }) => {
    check(
      isUUID(sagnexEventId) &&
        isUUID(sagnexTaskId) &&
        blocks.some((b) => b.id === blockId && b.type === "check" && !b.indent),
      "INVALID_BINDING",
    );
    const e = events.find(
      (e) => e.id === sagnexEventId && !e.archivedAt && !e.archived,
    );
    const t = e?.tasks?.find(
      (t) =>
        t.id === sagnexTaskId &&
        t.eventId === e.id &&
        !t.archivedAt &&
        !t.archived,
    );
    check(
      t &&
        typeof t.title === "string" &&
        typeof e.title === "string" &&
        !isSensitiveText(e.title) &&
        !isSensitiveText(t.title),
      "NOT_IN_FOCUS",
    );
    checkTitle(blocks.find((b) => b.id === blockId).text, e, t, events);
    return {
      blockId,
      sagnexEventId,
      sagnexTaskId,
      sagnexEventTitle: e.title,
      sagnexTaskTitle: t.title,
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
    const events = compactEvents(focusData()),
      brief = compactBrief(sag("brief"));
    const latestProgress = events.flatMap((e) =>
      (e.tasks || []).map((t) => ({
        eventId: e.id,
        taskId: t.id,
        latest: t.latestComment,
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
  const { expectedRev, expectedToken, blocks, bindings } = resume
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
  const plannedBindings = authoritative(bindings, clean);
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
    };
    saveLedger(l);
  }
  let doc = d;
  if (!applied) {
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
      doc = replace(file);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  }
  check(
    (doc.id ?? doc.noteId) === "today" &&
      doc.rev === expectedRev + 1 &&
      typeof doc.contentHash === "string" &&
      doc.contentHash &&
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
