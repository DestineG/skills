#!/usr/bin/env node
import {
  run,
  input,
  flag,
  check,
  sha16,
  isSensitiveText,
  saveLedger,
  now,
} from "./bridge-ledger.mjs";
import { advance, scan, commit, sag, inbox, notice } from "./bridge-core.mjs";
import { status } from "./reconcile.mjs";

run((l, cmd) => {
  const all = Object.values(l.notes).flatMap((n) =>
    Object.values(n.proposedKeys),
  );
  if (cmd === "resolve-proposal") {
    const proposal = all.find((p) => p.proposalId === flag("proposal-id")),
      resolution = flag("status");
    check(
      proposal?.status === "pending" &&
        ["accepted", "dismissed"].includes(resolution),
      "INVALID_RESOLUTION",
    );
    proposal.status = resolution;
    proposal.resolvedAt = now();
    if (resolution === "dismissed")
      l.notes[proposal.noteId].dismissedKeys[proposal.dedupeKey] = {
        proposalId: proposal.proposalId,
      };
    saveLedger(l);
    return proposal;
  }
  check(
    ["collect", "commit-safe", "record-proposals", "ack-local"].includes(cmd),
  );
  const today = scan(l, "today"),
    scratch = scan(l, "scratch"),
    plans = { today, scratch };
  if (cmd === "collect") {
    const list = sag("list");
    const events = (list.events || list)
      .filter((e) => !e.archivedAt && !e.archived)
      .map(({ id, title, revision, kind }) => ({ id, title, revision, kind }));
    return {
      ...today.result,
      scratch: scratch.items,
      skipped: [...today.result.skipped, ...scratch.result.skipped],
      sensitiveSkipped: [
        ...today.result.sensitiveSkipped,
        ...scratch.result.sensitiveSkipped,
      ],
      hashDrift: today.hashDrift || scratch.hashDrift,
      driftedNotes: Object.values(plans)
        .filter((p) => p.hashDrift)
        .map((p) => p.id),
      pendingIntentKeys: Object.fromEntries(
        Object.entries(plans).map(([id, plan]) => [
          id,
          Object.keys(plan.n.pendingIntents),
        ]),
      ),
      todayRev: today.d.rev,
      scratchRev: scratch.d.rev,
      events,
      inbox: inbox(),
      untrustedDataNotice: notice,
    };
  }
  const p = input();
  if (cmd === "commit-safe") return commit(l, plans, p);
  if (cmd === "ack-local") {
    const reviewed = [];
    const entries = p.items ?? p.reviewed;
    check(Array.isArray(entries) && entries.length);
    for (const { noteId, blockId, dedupeKey, fingerprint } of entries) {
      check(
        ["today", "scratch"].includes(noteId) &&
          typeof dedupeKey === "string" &&
          /^[a-f0-9]{16}$/.test(dedupeKey),
      );
      check(!plans[noteId].hashDrift, "BASELINE_HASH_DRIFT");
      const { n, items, result } = plans[noteId];
      check(
        !n.replaceIntent &&
          !n.pendingIntents[dedupeKey] &&
          !result.sensitiveSkipped.some((i) => i.blockId === blockId),
        "INVALID_LOCAL_ACK",
      );
      const item = items.find(
        (i) =>
          i.blockId === blockId &&
          i.dedupeKey === dedupeKey &&
          i.fingerprint === fingerprint,
      );
      check(
        item &&
          !item.binding &&
          (item.type !== "check" ||
            item.checked ||
            item.indent === 1 ||
            item.removed) &&
          !item.requiresProposal &&
          !isSensitiveText(item.text),
        "INVALID_LOCAL_ACK",
      );
      n.reviewedLocalKeys[dedupeKey] = {
        blockId,
        fingerprint,
        reviewedAt: now(),
      };
      reviewed.push(dedupeKey);
    }
    saveLedger(l);
    return { reviewed, advanced: advance(l, plans) };
  }
  const recorded = [];
  for (const {
    noteId,
    blockId,
    fingerprint,
    dedupeKey: sourceKey,
    category,
    title,
    suggestedAction,
    proposalId = "P" + (all.length + 1),
  } of p.proposals) {
    check(
      ["today", "scratch"].includes(noteId) &&
        typeof sourceKey === "string" &&
        /^[a-f0-9]{16}$/.test(sourceKey),
    );
    check(!plans[noteId].hashDrift, "BASELINE_HASH_DRIFT");
    const { items, n } = plans[noteId];
    const done = category === "done" && noteId === "today";
    const dedupeKey = done ? sha16("done:" + sourceKey) : sourceKey;
    if (status(n, dedupeKey)) continue;
    const original = items.find(
      (i) =>
        i.blockId === blockId &&
        i.dedupeKey === sourceKey &&
        i.fingerprint === fingerprint,
    );
    const receipt = n.committedKeys[sourceKey];
    const committedCheck =
      receipt?.checkedMapped &&
      receipt.pullGen === n.pullGen &&
      receipt.blockId === blockId &&
      receipt.fingerprint === fingerprint;
    check(
      !n.replaceIntent &&
        !n.pendingIntents[sourceKey] &&
        (done ? original?.after === true || committedCheck : original),
      "INVALID_PROPOSAL",
    );
    check(
      [category, title, suggestedAction, proposalId].every(
        (s) => typeof s === "string" && s.trim() && !isSensitiveText(s),
      ) && !all.some((i) => i.proposalId === proposalId),
    );
    const item = {
      proposalId,
      sourceKey,
      noteId,
      blockId,
      fingerprint,
      dedupeKey,
      category,
      title,
      suggestedAction,
      status: "pending",
      createdAt: now(),
    };
    n.proposedKeys[dedupeKey] = item;
    all.push(item);
    recorded.push(item);
  }
  saveLedger(l);
  return { recorded, advanced: advance(l, plans) };
});
