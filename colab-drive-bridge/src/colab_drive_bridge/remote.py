"""Remote bash script rendering and Colab kernel execution wrapper."""

from __future__ import annotations

import base64
import json
import posixpath
import shlex
from typing import Iterable

from colab_drive_bridge import __version__


def quote_sh(value: str) -> str:
    return shlex.quote(value)


def wrap_bash_in_python(script: str, *, heartbeat_s: int = 20) -> str:
    """Wrap a bash script in Python for `colab exec`.

    - Decodes the bash script from base64 and writes it to `/tmp/cdb/<uuid>.sh`
      to completely eliminate nested-quote escaping bugs.
    - Executes via `Popen(stdout=PIPE, stderr=STDOUT)` and forwards every line
      through Python `print(..., flush=True)` so Colab kernels stream output
      reliably back to the CLI client.
    - Runs a daemon heartbeat thread emitting `[cdb-heartbeat]` every
      `heartbeat_s` seconds of silence so `colab exec --timeout` (inactivity
      timeout) never kills long-running transfers.
    """
    payload = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return (
        "import base64, os, subprocess, sys, threading, time, uuid\n"
        "os.makedirs('/tmp/cdb', exist_ok=True)\n"
        "script_path = f'/tmp/cdb/{uuid.uuid4().hex}.sh'\n"
        f"script_bytes = base64.b64decode({payload!r})\n"
        "with open(script_path, 'wb') as _f:\n"
        "    _f.write(script_bytes)\n"
        "os.chmod(script_path, 0o700)\n"
        "stop_event = threading.Event()\n"
        "start_ts = time.monotonic()\n"
        "last_out = [start_ts]\n"
        f"hb_interval = {int(heartbeat_s)}\n"
        "def _heartbeat():\n"
        "    while not stop_event.wait(1.0):\n"
        "        now = time.monotonic()\n"
        "        if hb_interval > 0 and (now - last_out[0]) >= hb_interval:\n"
        "            elapsed = int(now - start_ts)\n"
        "            print(f'[cdb-heartbeat] elapsed={elapsed}s', flush=True)\n"
        "            last_out[0] = now\n"
        "hb_thread = threading.Thread(target=_heartbeat, daemon=True)\n"
        "hb_thread.start()\n"
        "rc = 1\n"
        "try:\n"
        "    proc = subprocess.Popen(\n"
        "        ['bash', '-euo', 'pipefail', script_path],\n"
        "        stdout=subprocess.PIPE,\n"
        "        stderr=subprocess.STDOUT,\n"
        "        text=True,\n"
        "        bufsize=1,\n"
        "        encoding='utf-8',\n"
        "        errors='replace',\n"
        "    )\n"
        "    assert proc.stdout is not None\n"
        "    for line in proc.stdout:\n"
        "        last_out[0] = time.monotonic()\n"
        "        print(line, end='', flush=True)\n"
        "    rc = proc.wait()\n"
        "finally:\n"
        "    stop_event.set()\n"
        "    hb_thread.join(timeout=2.0)\n"
        "    try:\n"
        "        os.remove(script_path)\n"
        "    except OSError:\n"
        "        pass\n"
        "    print(f'__CDB_RC__={rc}', flush=True)\n"
    )


def render_bootstrap_script(
    *,
    remote_name: str,
    hub_dirs: list[str],
    staged_conf_path: str = "/tmp/cdb_rclone.conf",
    conf_only: bool = False,
) -> str:
    """Render the VM bootstrap script.

    Expects `rclone.conf` to have been uploaded beforehand via `colab upload`
    to `staged_conf_path`, so credentials never appear in `colab exec` history.
    """
    lines = [
        "set -euo pipefail",
        "mkdir -p /root/.config/rclone",
        f"if [ ! -f {quote_sh(staged_conf_path)} ]; then",
        f"  echo 'Uploaded rclone.conf not found at {staged_conf_path}' >&2",
        "  exit 1",
        "fi",
        f"mv -f {quote_sh(staged_conf_path)} /root/.config/rclone/rclone.conf",
        "chmod 600 /root/.config/rclone/rclone.conf",
    ]
    if not conf_only:
        lines.extend(
            [
                "if ! command -v zstd >/dev/null 2>&1; then",
                "  apt-get update -qq && apt-get install -y -qq zstd >/dev/null",
                "fi",
                "if ! command -v rclone >/dev/null 2>&1; then",
                "  curl -fsSL https://rclone.org/install.sh | bash >/dev/null",
                "fi",
            ]
        )
    lines.append(f"rclone about {quote_sh(remote_name + ':')} --json >/dev/null")
    if not conf_only:
        for d in hub_dirs:
            lines.append(f"rclone mkdir {quote_sh(d)}")
    lines.append('echo "BOOTSTRAP_OK"')
    return "\n".join(lines) + "\n"


def render_transfer_script(
    *,
    op: str,
    src: str,
    dest: str,
    mkdir_dest: bool = False,
    transfers: int = 8,
    checkers: int = 16,
    drive_chunk_size: str = "128M",
    retries: int = 5,
    low_level_retries: int = 20,
    multi_thread_streams: int = 4,
    checksum: bool = False,
    dry_run: bool = False,
    exclude: Iterable[str] = (),
) -> str:
    """Render a push or pull rclone bash script."""
    flags = [
        f"--transfers={transfers}",
        f"--checkers={checkers}",
        f"--drive-chunk-size={drive_chunk_size}",
        f"--retries={retries}",
        f"--low-level-retries={low_level_retries}",
        f"--multi-thread-streams={multi_thread_streams}",
        "--fast-list",
        "--stats=10s",
        "-v",
    ]
    if checksum:
        flags.append("--checksum")
    if dry_run:
        flags.append("--dry-run")
    for pat in exclude:
        flags.append(f"--exclude={pat}")

    cmd_parts = ["rclone", op, src, dest, *flags]
    cmd_str = " ".join(quote_sh(p) for p in cmd_parts)

    lines = ["set -euo pipefail"]
    if mkdir_dest:
        lines.append(f"mkdir -p {quote_sh(dest)}")
    lines.append(cmd_str)
    return "\n".join(lines) + "\n"


def render_background_job_script(
    *,
    tag: str,
    inner_script: str,
    kind: str = "job",
    meta: dict[str, object] | None = None,
) -> str:
    """Launch an arbitrary bash script in its own process group (`setsid`).

    State directory: `/tmp/cdb/jobs/<tag>/` containing:
      - `run.sh` (base64-decoded inner script, no nested-quote hazards)
      - `pgid` (process group ID)
      - `kind` (`watch`, `pull`, `job`, etc.)
      - `log` (combined stdout/stderr)
      - `exit_code` and `done` (written when the inner script exits)
      - `meta.json` (optional metadata)
    """
    job_dir = f"/tmp/cdb/jobs/{tag}"
    inner_b64 = base64.b64encode(inner_script.encode("utf-8")).decode("ascii")
    meta_b64 = base64.b64encode(
        json.dumps(meta or {}, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")

    wrapper = (
        "#!/usr/bin/env bash\n"
        "set +e\n"
        f"bash -euo pipefail {quote_sh(job_dir + '/run.sh')}\n"
        "rc=$?\n"
        f"echo \"$rc\" > {quote_sh(job_dir + '/exit_code')}\n"
        f"date -u +%FT%TZ > {quote_sh(job_dir + '/done')}\n"
        "exit \"$rc\"\n"
    )
    wrapper_b64 = base64.b64encode(wrapper.encode("utf-8")).decode("ascii")

    lines = [
        "set -euo pipefail",
        f"JOB_DIR={quote_sh(job_dir)}",
        'mkdir -p "$JOB_DIR"',
        'if [ -f "$JOB_DIR/pgid" ]; then',
        '  OLD_PGID=$(cat "$JOB_DIR/pgid")',
        '  if [ -n "$OLD_PGID" ] && kill -0 -- -"$OLD_PGID" 2>/dev/null; then',
        f'    echo "JOB_ALREADY_RUNNING tag={tag} pgid=$OLD_PGID log=$JOB_DIR/log"',
        "    exit 0",
        "  fi",
        "fi",
        'rm -f "$JOB_DIR/done" "$JOB_DIR/exit_code" "$JOB_DIR/paused"',
        f"printf '%s' {quote_sh(inner_b64)} | base64 -d > \"$JOB_DIR/run.sh\"",
        'chmod 700 "$JOB_DIR/run.sh"',
        f"printf '%s' {quote_sh(wrapper_b64)} | base64 -d > \"$JOB_DIR/wrapper.sh\"",
        'chmod 700 "$JOB_DIR/wrapper.sh"',
        f"printf '%s' {quote_sh(kind)} > \"$JOB_DIR/kind\"",
        f"printf '%s' {quote_sh(meta_b64)} | base64 -d > \"$JOB_DIR/meta.json\"",
        'setsid bash "$JOB_DIR/wrapper.sh" </dev/null > "$JOB_DIR/log" 2>&1 &',
        "PGID=$!",
        'echo "$PGID" > "$JOB_DIR/pgid"',
        f'echo "JOB_STARTED tag={tag} pgid=$PGID log=$JOB_DIR/log"',
    ]
    return "\n".join(lines) + "\n"


def render_watch_start_script(
    *,
    tag: str,
    src: str,
    target: str,
    interval: int = 180,
    transfers: int = 4,
    checkers: int = 8,
    drive_chunk_size: str = "128M",
    exclude: Iterable[str] = (),
    mode: str = "copy",
    max_delete: int = 20,
    min_age: str | None = None,
    bwlimit: str | None = None,
) -> str:
    """Render a process-group-managed background watcher script (B1, B2, P0-3, P0-5).

    - `mode="copy"` (default): append-only `rclone copy`.
    - `mode="mirror"`: `rclone sync` with `--max-delete=<max_delete>` safety cap,
      `--min-age=<min_age or '30s'>` (short enough to avoid delaying new ckpt uploads while
      still skipping actively-written files), and an empty-source guard that skips `sync`
      with a warning if `src` contains no non-temporary regular files (preventing an empty
      new-VM directory from wiping remote Drive checkpoints).
    - Runs `rclone` under `nice -n 10 ionice -c2 -n7` when available (graceful fallback
      with zero side effects) and optional `--bwlimit` to protect the Jupyter control channel.
    """
    if mode not in ("copy", "mirror"):
        raise ValueError(f"Invalid watch mode {mode!r}; expected 'copy' or 'mirror'.")
    if max_delete < 0:
        raise ValueError(f"max_delete must be non-negative, got {max_delete}.")

    default_excludes = ("*.tmp", "*.partial", "*.lock")
    all_excludes = list(default_excludes) + [p for p in exclude if p not in default_excludes]

    rclone_op = "sync" if mode == "mirror" else "copy"
    effective_min_age = min_age if min_age is not None else ("30s" if mode == "mirror" else None)

    rclone_cmd = [
        "rclone",
        rclone_op,
        src,
        target,
        f"--transfers={transfers}",
        f"--checkers={checkers}",
        f"--drive-chunk-size={drive_chunk_size}",
        "--retries=5",
        "--low-level-retries=20",
        "--fast-list",
    ]
    if mode == "mirror":
        rclone_cmd.append(f"--max-delete={int(max_delete)}")
    if effective_min_age:
        rclone_cmd.append(f"--min-age={effective_min_age}")
    if bwlimit:
        rclone_cmd.append(f"--bwlimit={bwlimit}")
    for pat in all_excludes:
        rclone_cmd.append(f"--exclude={pat}")

    rclone_line = " ".join(quote_sh(p) for p in rclone_cmd)
    if mode == "mirror":
        sync_body = (
            f"    _FIRST_FILE=$(find {quote_sh(src)} -type f ! -name '*.tmp' ! -name '*.partial' ! -name '*.lock' -print -quit 2>/dev/null || true)\n"
            '    if [ -z "$_FIRST_FILE" ]; then\n'
            f"      printf '[%s] WARNING: skipping mirror sync because source dir %s has no non-temporary files (protecting remote %s)\\n' \"$(date -u +%FT%TZ)\" {quote_sh(src)} {quote_sh(target)}\n"
            "    else\n"
            f"      printf '[%s] syncing (%s) %s -> %s\\n' \"$(date -u +%FT%TZ)\" {quote_sh(mode)} {quote_sh(src)} {quote_sh(target)}\n"
            f"      _run_rclone {rclone_line} || true\n"
            "    fi\n"
        )
    else:
        sync_body = (
            f"    printf '[%s] syncing (%s) %s -> %s\\n' \"$(date -u +%FT%TZ)\" {quote_sh(mode)} {quote_sh(src)} {quote_sh(target)}\n"
            f"    _run_rclone {rclone_line} || true\n"
        )

    inner_script = (
        "set -uo pipefail\n"
        "_run_rclone() {\n"
        "  local prefix=()\n"
        "  if command -v nice >/dev/null 2>&1; then\n"
        "    prefix+=(nice -n 10)\n"
        "  fi\n"
        "  if command -v ionice >/dev/null 2>&1 && ionice -c2 -n7 true 2>/dev/null; then\n"
        "    prefix+=(ionice -c2 -n7)\n"
        "  fi\n"
        '  if [ "${#prefix[@]}" -gt 0 ]; then\n'
        '    "${prefix[@]}" "$@"\n'
        "  else\n"
        '    "$@"\n'
        "  fi\n"
        "}\n"
        "while true; do\n"
        f"  if [ -d {quote_sh(src)} ]; then\n"
        f"{sync_body}"
        "  fi\n"
        f"  sleep {int(interval)}\n"
        "done\n"
    )
    meta: dict[str, object] = {
        "src": src,
        "target": target,
        "interval": interval,
        "tag": tag,
        "mode": mode,
    }
    if mode == "mirror":
        meta["max_delete"] = int(max_delete)
    if effective_min_age:
        meta["min_age"] = effective_min_age
    if bwlimit:
        meta["bwlimit"] = bwlimit

    return render_background_job_script(
        tag=tag,
        inner_script=inner_script,
        kind="watch",
        meta=meta,
    )


def render_job_stop_script(
    *,
    tag: str | None = None,
    only_kind: str | None = None,
    grace_s: int = 30,
) -> str:
    """Stop one or all background jobs by killing their entire process group."""
    stop_fn = f"""set -uo pipefail
stop_one() {{
  local job_dir="$1"
  local tag_name
  tag_name=$(basename "$job_dir")
  if [ ! -f "$job_dir/pgid" ]; then
    echo "JOB_NOT_FOUND tag=$tag_name"
    return 0
  fi
  local pgid
  pgid=$(cat "$job_dir/pgid")
  if [ -n "$pgid" ] && kill -0 -- -"$pgid" 2>/dev/null; then
    kill -CONT -- -"$pgid" 2>/dev/null || true
    kill -TERM -- -"$pgid" 2>/dev/null || true
    local waited=0
    while [ "$waited" -lt {int(grace_s)} ]; do
      if ! kill -0 -- -"$pgid" 2>/dev/null; then
        break
      fi
      sleep 1
      waited=$((waited + 1))
    done
    if kill -0 -- -"$pgid" 2>/dev/null; then
      kill -KILL -- -"$pgid" 2>/dev/null || true
    fi
  fi
  rm -f "$job_dir/pgid" "$job_dir/paused"
  echo "JOB_STOPPED tag=$tag_name pgid=$pgid"
}}
"""
    if tag is not None:
        return stop_fn + f"stop_one {quote_sh(f'/tmp/cdb/jobs/{tag}')}\n"

    kind_filter = (
        f'  if [ -f "$d/kind" ] && [ "$(cat "$d/kind")" != {quote_sh(only_kind)} ]; then continue; fi\n'
        if only_kind
        else ""
    )
    body = (
        "for d in /tmp/cdb/jobs/*; do\n"
        '  [ -d "$d" ] || continue\n'
        f"{kind_filter}"
        '  stop_one "$d"\n'
        "done\n"
        "for f in /tmp/colab_bridge_watch_*.pid; do\n"
        '  [ -f "$f" ] || continue\n'
        '  pid=$(cat "$f")\n'
        '  kill -TERM -- -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true\n'
        '  rm -f "$f"\n'
        "done\n"
    )
    return stop_fn + body


def render_job_signal_script(*, tag: str, sig: str) -> str:
    """Send SIGSTOP (pause) or SIGCONT (resume) to a job's process group."""
    job_dir = f"/tmp/cdb/jobs/{tag}"
    sig_upper = sig.upper()
    marker_op = (
        'touch "$JOB_DIR/paused"' if sig_upper == "STOP" else 'rm -f "$JOB_DIR/paused"'
    )
    return "\n".join(
        [
            "set -euo pipefail",
            f"JOB_DIR={quote_sh(job_dir)}",
            'if [ ! -f "$JOB_DIR/pgid" ]; then',
            f'  echo "No job {tag!r} found." >&2',
            "  exit 1",
            "fi",
            'PGID=$(cat "$JOB_DIR/pgid")',
            'if ! kill -0 -- -"$PGID" 2>/dev/null; then',
            f'  echo "Job {tag!r} (pgid=$PGID) is not running." >&2',
            "  exit 1",
            "fi",
            f'kill -{sig_upper} -- -"$PGID"',
            marker_op,
            f'echo "JOB_SIGNAL tag={tag} sig={sig_upper} pgid=$PGID"',
        ]
    ) + "\n"


def render_job_inspect_python(*, tag: str | None = None, only_kind: str | None = None) -> str:
    """Python snippet for `colab_exec_json` that inspects `/tmp/cdb/jobs`."""
    return (
        "import json, os, pathlib\n"
        "root = pathlib.Path('/tmp/cdb/jobs')\n"
        f"target_tag = {tag!r}\n"
        f"only_kind = {only_kind!r}\n"
        "def _inspect(d):\n"
        "    kind = (d / 'kind').read_text().strip() if (d / 'kind').is_file() else 'job'\n"
        "    pgid = None\n"
        "    alive = False\n"
        "    if (d / 'pgid').is_file():\n"
        "        try:\n"
        "            pgid = int((d / 'pgid').read_text().strip())\n"
        "            os.kill(-pgid, 0)\n"
        "            alive = True\n"
        "            stat_p = pathlib.Path(f'/proc/{pgid}/stat')\n"
        "            if stat_p.is_file():\n"
        "                s_txt = stat_p.read_text(encoding='utf-8', errors='replace')\n"
        "                rparen = s_txt.rfind(')')\n"
        "                if rparen != -1 and s_txt[rparen + 1:].strip().startswith('Z'):\n"
        "                    alive = False\n"
        "        except Exception:\n"
        "            alive = False\n"
        "    exit_code = None\n"
        "    if (d / 'exit_code').is_file():\n"
        "        try:\n"
        "            exit_code = int((d / 'exit_code').read_text().strip())\n"
        "        except Exception:\n"
        "            exit_code = None\n"
        "    paused = alive and (d / 'paused').is_file()\n"
        "    if (d / 'done').is_file():\n"
        "        state = 'done' if exit_code == 0 else 'failed'\n"
        "        paused = False\n"
        "    elif paused:\n"
        "        state = 'paused'\n"
        "    elif alive:\n"
        "        state = 'running'\n"
        "    else:\n"
        "        state = 'stopped' if pgid is not None else 'missing'\n"
        "    log_tail = ''\n"
        "    if (d / 'log').is_file():\n"
        "        lines = (d / 'log').read_text(encoding='utf-8', errors='replace').splitlines()\n"
        "        log_tail = '\\n'.join(lines[-20:])\n"
        "    meta = {}\n"
        "    if (d / 'meta.json').is_file():\n"
        "        try:\n"
        "            meta = json.loads((d / 'meta.json').read_text(encoding='utf-8'))\n"
        "        except Exception:\n"
        "            meta = {}\n"
        "    return {\n"
        "        'tag': d.name,\n"
        "        'kind': kind,\n"
        "        'state': state,\n"
        "        'pgid': pgid,\n"
        "        'paused': paused,\n"
        "        'exit_code': exit_code,\n"
        "        'log': str(d / 'log'),\n"
        "        'log_tail': log_tail,\n"
        "        'meta': meta,\n"
        "    }\n"
        "if target_tag is not None:\n"
        "    d = root / target_tag\n"
        "    if not d.is_dir():\n"
        "        _result = {'tag': target_tag, 'state': 'missing', 'exit_code': None, 'pgid': None, 'paused': False}\n"
        "    else:\n"
        "        _result = _inspect(d)\n"
        "else:\n"
        "    items = []\n"
        "    if root.is_dir():\n"
        "        for d in sorted(root.iterdir()):\n"
        "            if d.is_dir():\n"
        "                info = _inspect(d)\n"
        "                if only_kind is None or info['kind'] == only_kind:\n"
        "                    items.append(info)\n"
        "    _result = {'jobs': items}\n"
    )


def render_pack_script(
    *,
    src: str,
    name: str,
    snap_dir: str,
    created_at: str,
    note: str = "",
    exclude: Iterable[str] = (),
    zstd_level: int = 3,
    stream: bool = False,
    drive_chunk_size: str = "128M",
    tool_version: str = __version__,
) -> str:
    """Render an atomic, checksummed pack script (B1, B4)."""
    src_clean = src.rstrip("/") or "/"
    parent_dir = posixpath.dirname(src_clean) or "/"
    base_name = posixpath.basename(src_clean)

    exclude_args = " ".join(
        f"--exclude={quote_sh(p)}" for p in ("__pycache__", "*.pyc", ".cache", *exclude)
    )
    base_meta = {
        "name": name,
        "source_path": src_clean,
        "parent_dir": parent_dir,
        "base_name": base_name,
        "created_at": created_at,
        "note": note,
        "tool_version": tool_version,
    }
    base_meta_b64 = base64.b64encode(
        json.dumps(base_meta, ensure_ascii=False).encode("utf-8")
    ).decode("ascii")

    archive_partial = f"{snap_dir}/archive.tar.zst.partial"
    archive_final = f"{snap_dir}/archive.tar.zst"
    meta_partial = f"{snap_dir}/meta.json.partial"
    meta_final = f"{snap_dir}/meta.json"
    req_final = f"{snap_dir}/requirements.txt"

    if stream:
        upload_section = "\n".join(
            [
                f"tar {exclude_args} -C {quote_sh(parent_dir)} -cf - {quote_sh(base_name)} \\",
                f"  | zstd -T0 -{int(zstd_level)} -q \\",
                f"  | rclone rcat {quote_sh(archive_partial)}",
                f"rclone moveto {quote_sh(archive_partial)} {quote_sh(archive_final)} --retries=5 --low-level-retries=20",
                'ARCHIVE_SHA256=""',
                f"ARCHIVE_BYTES=$(rclone size {quote_sh(archive_final)} --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get(\"bytes\", 0))' || echo 0)",
            ]
        )
    else:
        upload_section = "\n".join(
            [
                f"tar {exclude_args} -C {quote_sh(parent_dir)} -cf - {quote_sh(base_name)} \\",
                f'  | zstd -T0 -{int(zstd_level)} -q -o "$TMP_DIR/archive.tar.zst"',
                'ARCHIVE_SHA256=$(sha256sum "$TMP_DIR/archive.tar.zst" | awk \'{print $1}\')',
                'ARCHIVE_BYTES=$(stat -c%s "$TMP_DIR/archive.tar.zst")',
                f'rclone copyto "$TMP_DIR/archive.tar.zst" {quote_sh(archive_partial)} '
                f"--drive-chunk-size={quote_sh(drive_chunk_size)} --retries=5 --low-level-retries=20 "
                "--stats=15s --stats-one-line",
                f"rclone moveto {quote_sh(archive_partial)} {quote_sh(archive_final)} --retries=5 --low-level-retries=20",
            ]
        )

    py_build_meta = (
        "import base64, json, sys; "
        "m = json.loads(base64.b64decode(sys.argv[1]).decode('utf-8')); "
        "m['sha256'] = sys.argv[2] or None; "
        "m['bytes'] = int(sys.argv[3]); "
        "m['python_version'] = sys.argv[4]; "
        "m['cuda'] = sys.argv[5] or None; "
        "open(sys.argv[6], 'w', encoding='utf-8').write(json.dumps(m, indent=2, ensure_ascii=False) + '\\n'); "
        "print('__CDB_PACK_META__' + json.dumps(m, ensure_ascii=False))"
    )

    lines = [
        "set -euo pipefail",
        f"if [ ! -e {quote_sh(src_clean)} ]; then",
        f"  printf 'Source path does not exist: %s\\n' {quote_sh(src_clean)} >&2",
        "  exit 1",
        "fi",
        'TMP_DIR=$(mktemp -d /tmp/cdb_pack_XXXXXX)',
        'trap \'rm -rf "$TMP_DIR"\' EXIT',
        f"if [ -x {quote_sh(src_clean + '/bin/python')} ]; then",
        f"  PY_VER=$({quote_sh(src_clean + '/bin/python')} -c 'import platform; print(platform.python_version())' 2>/dev/null || echo '')",
        "else",
        "  PY_VER=$(python3 -c 'import platform; print(platform.python_version())' 2>/dev/null || echo '')",
        "fi",
        "CUDA_VER=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1 || echo '')",
        f"if [ -x {quote_sh(src_clean + '/bin/pip')} ]; then",
        f"  {quote_sh(src_clean + '/bin/pip')} freeze > \"$TMP_DIR/requirements.txt\" || true",
        "fi",
        f"rclone mkdir {quote_sh(snap_dir)}",
        upload_section,
        'if [ -f "$TMP_DIR/requirements.txt" ]; then',
        f'  rclone copyto "$TMP_DIR/requirements.txt" {quote_sh(req_final)} --retries=5 --low-level-retries=20',
        "fi",
        f'python3 -c {quote_sh(py_build_meta)} {quote_sh(base_meta_b64)} "$ARCHIVE_SHA256" "$ARCHIVE_BYTES" "$PY_VER" "$CUDA_VER" "$TMP_DIR/meta.json"',
        f'rclone copyto "$TMP_DIR/meta.json" {quote_sh(meta_partial)} --retries=5 --low-level-retries=20',
        f"rclone moveto {quote_sh(meta_partial)} {quote_sh(meta_final)} --retries=5 --low-level-retries=20",
        f'printf "PACK_OK: %s\\n" {quote_sh(snap_dir)}',
    ]
    return "\n".join(lines) + "\n"


def render_unpack_script(
    *,
    snap_dir: str,
    dest: str | None = None,
    verify: bool = True,
    stream: bool = False,
    force: bool = False,
) -> str:
    """Render a staging + checksum-verified unpack script (B4)."""
    archive_remote = f"{snap_dir}/archive.tar.zst"
    meta_remote = f"{snap_dir}/meta.json"
    dest_override = quote_sh(dest) if dest else '""'
    do_verify = "1" if (verify and not stream) else "0"
    do_force = "1" if force else "0"

    py_parse_meta = (
        "import json, platform, sys; "
        "raw = sys.argv[1]; "
        "m = json.loads(raw) if raw.strip() else {}; "
        "vm_py = platform.python_version(); "
        "meta_py = m.get('python_version') or ''; "
        "mismatch = bool(meta_py and vm_py and meta_py.split('.')[:2] != vm_py.split('.')[:2]); "
        "print(m.get('parent_dir', '/content')); "
        "print(m.get('base_name', '')); "
        "print(m.get('sha256') or ''); "
        "print(meta_py); "
        "print(vm_py); "
        "print('1' if mismatch else '0')"
    )

    py_emit_result = (
        "import json, sys; "
        "res = {"
        "'target_parent': sys.argv[1], "
        "'target_path': sys.argv[2], "
        "'sha256_verified': sys.argv[3] == '1', "
        "'expected_sha256': sys.argv[4] or None, "
        "'actual_sha256': sys.argv[5] or None, "
        "'python_mismatch': sys.argv[6] == '1', "
        "'meta_python': sys.argv[7] or None, "
        "'vm_python': sys.argv[8] or None"
        "}; "
        "print('__CDB_UNPACK_RESULT__' + json.dumps(res, ensure_ascii=False))"
    )

    lines = [
        "set -euo pipefail",
        f'META_JSON=$(rclone cat {quote_sh(meta_remote)} 2>/dev/null || echo "{{}}")',
        f'mapfile -t _META_LINES < <(python3 -c {quote_sh(py_parse_meta)} "$META_JSON")',
        'META_PARENT="${_META_LINES[0]:-/content}"',
        'BASE_NAME="${_META_LINES[1]:-}"',
        'EXPECTED_SHA="${_META_LINES[2]:-}"',
        'META_PY="${_META_LINES[3]:-}"',
        'VM_PY="${_META_LINES[4]:-}"',
        'PY_MISMATCH="${_META_LINES[5]:-0}"',
        f"TARGET_PARENT={dest_override}",
        'if [ -z "$TARGET_PARENT" ]; then',
        '  TARGET_PARENT="$META_PARENT"',
        "fi",
        'if [ "$PY_MISMATCH" = "1" ]; then',
        '  printf "WARNING: snapshot python_version (%s) differs from VM python (%s)\\n" "$META_PY" "$VM_PY" >&2',
        "fi",
        'mkdir -p "$TARGET_PARENT"',
        'if [ -n "$BASE_NAME" ] && [ -e "$TARGET_PARENT/$BASE_NAME" ]; then',
        f'  if [ "{do_force}" != "1" ]; then',
        '    printf "GUARDRAIL: target already exists: %s (pass --force to overwrite)\\n" "$TARGET_PARENT/$BASE_NAME" >&2',
        "    exit 8",
        "  fi",
        "fi",
        'SAFE_TAG="${BASE_NAME:-snapshot}"',
        'STAGING_DIR="$TARGET_PARENT/.cdb_staging_${SAFE_TAG}_$$"',
        'rm -rf "$STAGING_DIR" && mkdir -p "$STAGING_DIR/extract"',
        'trap \'rm -rf "$STAGING_DIR"\' EXIT',
        'ACTUAL_SHA=""',
        'SHA_VERIFIED="0"',
        f'if [ "{do_verify}" = "1" ]; then',
        f'  rclone copyto {quote_sh(archive_remote)} "$STAGING_DIR/archive.tar.zst" --retries=5 --low-level-retries=20 --multi-thread-streams=4',
        '  ACTUAL_SHA=$(sha256sum "$STAGING_DIR/archive.tar.zst" | awk \'{print $1}\')',
        '  if [ -n "$EXPECTED_SHA" ]; then',
        '    if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then',
        '      printf "INTEGRITY_ERROR: sha256 mismatch expected=%s actual=%s\\n" "$EXPECTED_SHA" "$ACTUAL_SHA" >&2',
        "      exit 7",
        "    fi",
        '    SHA_VERIFIED="1"',
        "  fi",
        '  zstd -d -T0 -q -c "$STAGING_DIR/archive.tar.zst" | tar -C "$STAGING_DIR/extract" -xf -',
        "else",
        f'  rclone cat {quote_sh(archive_remote)} | zstd -d -T0 -q | tar -C "$STAGING_DIR/extract" -xf -',
        "fi",
        'TARGET_PATH="$TARGET_PARENT"',
        'if [ -n "$BASE_NAME" ] && [ -e "$STAGING_DIR/extract/$BASE_NAME" ]; then',
        '  TARGET_PATH="$TARGET_PARENT/$BASE_NAME"',
        '  if [ -e "$TARGET_PATH" ]; then rm -rf "$TARGET_PATH"; fi',
        '  mv "$STAGING_DIR/extract/$BASE_NAME" "$TARGET_PATH"',
        "else",
        '  shopt -s dotglob nullglob',
        '  for item in "$STAGING_DIR/extract"/*; do',
        '    item_name=$(basename "$item")',
        '    if [ -e "$TARGET_PARENT/$item_name" ]; then',
        f'      if [ "{do_force}" != "1" ]; then',
        '        printf "GUARDRAIL: target already exists: %s (pass --force to overwrite)\\n" "$TARGET_PARENT/$item_name" >&2',
        "        exit 8",
        "      fi",
        '      rm -rf "$TARGET_PARENT/$item_name"',
        "    fi",
        '    mv "$item" "$TARGET_PARENT/$item_name"',
        "  done",
        "fi",
        f'python3 -c {quote_sh(py_emit_result)} "$TARGET_PARENT" "$TARGET_PATH" "$SHA_VERIFIED" "$EXPECTED_SHA" "$ACTUAL_SHA" "$PY_MISMATCH" "$META_PY" "$VM_PY"',
        'printf "UNPACK_OK -> %s\\n" "$TARGET_PATH"',
    ]
    return "\n".join(lines) + "\n"
