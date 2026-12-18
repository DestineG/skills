import { sha16, normalizeText, isSensitiveText } from "./bridge-ledger.mjs";
export function status(n, k) {
  return n.committedKeys[k] || n.legacyCommentKeys?.[k]
    ? "committed"
    : n.dismissedKeys[k]
      ? "dismissed"
      : n.reviewedLocalKeys[k]
        ? "reviewed"
        : n.proposedKeys[k]?.status;
}
export function matchDiff(n, d) {
  const changes = [...(d.added || [])];
  const old = new Map(n.baselineBlocks.map((b) => [b.id, b]));
  for (const u of d.updated || []) {
    old.set(u.blockId, {
      id: u.blockId,
      text: u.beforeText,
      parentId: u.beforeParentId ?? null,
      type: u.beforeType || "text",
      indent: u.beforeIndent,
    });
    changes.push({
      id: u.blockId,
      parentId: u.afterParentId ?? u.parentId ?? null,
      text: u.afterText,
      type: u.afterType || "text",
      indent: u.afterIndent,
    });
  }
  for (const c of d.checkedChanged || []) {
    const b = {
      id: c.blockId,
      type: "check",
      text: c.text,
      parentId: c.parentId ?? null,
      indent: 0,
    };
    old.set(b.id, { ...b, ...old.get(b.id), checked: c.before });
    changes.push({ ...b, checked: c.after });
  }
  const result = classify(n, "today", changes, old, true);
  return {
    ...result,
    fromRev: d.fromRev,
    toRev: d.toRev,
    unmappedItems: result.unmappedToday,
  };
}
// A v1 ledger has no paper snapshot. Reverse only a verified diff.
export function previous(n, blocks, d) {
  if (n.baselineBlocks.length || !d)
    return new Map(n.baselineBlocks.map((b) => [b.id, b]));
  const old = new Map(blocks.map((b) => [b.id, { ...b }]));
  for (const b of d.added || []) old.delete(b.id);
  for (const b of d.removed || []) old.set(b.id, b);
  for (const u of d.updated || [])
    Object.assign(old.get(u.blockId), {
      text: u.beforeText,
      type: u.beforeType,
      parentId: u.beforeParentId,
      indent: u.beforeIndent,
    });
  for (const c of d.checkedChanged || [])
    Object.assign(old.get(c.blockId), { checked: c.before });
  return old;
}
export function classify(
  n,
  noteId,
  blocks,
  old = previous(n, blocks),
  partial = false,
) {
  const checkedMapped = [],
    indentedNotesMapped = [],
    unmappedToday = [],
    scratch = [],
    sensitiveSkipped = [],
    skipped = [];
  const current = new Map(blocks.map((b) => [b.id, b]));
  function binding(id) {
    if (!id) return;
    const b = current.get(id),
      o = old.get(id),
      link = n.blockBindings[id];
    if (!link?.sagnexTaskId || link.drifted) return;
    if (!b && partial) return link;
    if (
      b?.type === "check" &&
      o?.type === "check" &&
      o.text === b.text &&
      b.indent === 0 &&
      !b.parentId &&
      o.indent === 0 &&
      !o.parentId
    )
      return link;
  }
  function emit(b, bucket, key, extra = {}) {
    const fingerprint = sha16(b.id + ":" + normalizeText(b.text));
    const dedupeKey =
      noteId === "today" && n.pullGen
        ? sha16(n.pullGen + ":" + key)
        : key || fingerprint;
    const state = status(n, dedupeKey);
    if (state)
      return skipped.push({
        noteId,
        blockId: b.id,
        fingerprint,
        dedupeKey,
        status: state,
      });
    bucket.push({
      ...b,
      noteId,
      blockId: b.id,
      fingerprint,
      dedupeKey,
      ...extra,
    });
  }
  for (const b of blocks) {
    const o = old.get(b.id),
      text = b.text.trim();
    if (
      noteId === "today" &&
      o &&
      ["type", "checked", "indent", "parentId", "text"].every(
        (k) => o[k] === b[k],
      )
    )
      continue;
    if (isSensitiveText(text)) {
      sensitiveSkipped.push({ noteId, blockId: b.id, summary: "[redacted]" });
      continue;
    }
    if (noteId === "scratch") {
      if (text)
        emit(b, scratch, null, {
          requiresProposal:
            !!n.inboxCommittedBlocks[b.id] ||
            Object.values(n.pendingIntents).some(
              (v) =>
                v.blockId === b.id &&
                v.fingerprint !== sha16(b.id + ":" + normalizeText(text)),
            ),
        });
      continue;
    }
    const link = binding(b.id),
      parent = binding(b.parentId);
    if (link && o?.checked === false && b.checked === true) {
      emit(b, checkedMapped, sha16("check:" + b.id + ":true:" + b.text), {
        before: false,
        after: true,
        binding: link,
        sagnexTaskId: link.sagnexTaskId,
        content: "今日已勾选：" + text,
      });
    } else if (
      text &&
      parent &&
      b.type === "text" &&
      b.indent === 1 &&
      (!o ||
        (o.parentId === b.parentId &&
          o.type === "text" &&
          o.indent === 1 &&
          o.text !== b.text)) &&
      !(!o && (/^b_.*_ctx$/.test(b.id) || /^上次进展[:：]/.test(text)))
    ) {
      emit(
        b,
        indentedNotesMapped,
        sha16((o ? "upd:" : "add:") + b.id + ":" + b.parentId + ":" + text),
        { binding: parent, sagnexTaskId: parent.sagnexTaskId, content: text },
      );
    } else if (text || o)
      emit(b, unmappedToday, sha16("local:" + JSON.stringify(b)));
  }
  if (noteId === "today" && !partial)
    for (const b of old.values())
      if (!current.has(b.id) && isSensitiveText(b.text))
        sensitiveSkipped.push({ noteId, blockId: b.id, summary: "[redacted]" });
      else if (!current.has(b.id))
        emit(b, unmappedToday, sha16("removed:" + b.id + ":" + b.text), {
          removed: true,
        });
  return {
    checkedMapped,
    indentedNotesMapped,
    unmappedToday,
    scratch,
    sensitiveSkipped,
    skipped,
  };
}
