"""Step B (Architecture A'): opt-in HOLDING, Commit-Only hot-patch, 6 reproducibility gates, and release/sweep safety."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from colab_ml_runner.adapters.git import GitSnapshotInfo
from colab_ml_runner.cli import app
from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.failure_policy import classify_failure_kind
from colab_ml_runner.hot_patch import (
    PATCH_REQUEST_FILENAME,
    RELEASE_REQUEST_FILENAME,
    build_clean_failed_artifacts_script,
    claim_request_file,
    evaluate_hold_eligibility,
    find_affected_done_steps,
    find_config_files_changed,
    find_forbidden_dependency_files,
    hold_listener_alive,
    prepare_and_submit_patch,
    scan_diff_relaxations,
    submit_release,
    validate_patch_gates,
    write_request_atomic,
)
from colab_ml_runner.manifest import build_manifest, verify_output_dir
from colab_ml_runner.plan import collect_plan_warnings, parse_plan_dict, validate_against_schema
from colab_ml_runner.stages import RunOrchestrator, sweep_orphans
from colab_ml_runner.state import RunState, StateStore, utc_now_iso
from colab_ml_runner.wait_event import write_listener_heartbeat

from test_orchestrator_flows import RichFakeBridge, RichFakeOperator, _make_clock

SHA0 = "aabbccddeeff00112233445566778899aabbccdd"
SHA1 = "11223344556677889900aabbccddeeff11223344"
TAR0_SHA = "0" * 64
TAR1_SHA = "1" * 64
PIP0_SHA = "a" * 64
PIP1_SHA = "a" * 64

CKPT_TB = (
    "Traceback (most recent call last):\n"
    '  File "/content/mlr/code/train/train_precip.py", line 101, in load_stage1b\n'
    'RuntimeError: missing 559 backbone keys\n'
)

BASE_HOLD_PLAN: dict[str, Any] = {
    "task": "stepb-exp",
    "gpu_priority": ["A100"],
    "cu_budget": 60.0,
    "max_gpu_hours": 6.0,
    "on_step_fail": "hold",
    "hold_timeout_min": 10.0,
    "smoke": {"local_cmd": "python smoke.py"},
    "inputs": [
        {"alias": "ckpts", "kind": "artifact", "id": "ck", "drive_path": "ckpt/prev"},
        {"alias": "big", "kind": "dataset", "id": "bg", "drive_path": "cache/datasets/big"},
    ],
    "steps": [
        {
            "id": "sync",
            "kind": "preprocess",
            "io": "overlap",
            "cmd": "python scripts/sync.py",
            "code_paths": ["scripts/sync.py"],
            "max_retries": 0,
        },
        {
            "id": "train",
            "kind": "train",
            "io": "overlap",
            "cmd": "python train/train_precip.py",
            "inputs": ["ckpts", "big"],
            "max_retries": 1,
        },
    ],
}

DRIVE = {"ckpt/prev": "x", "cache/datasets/big": "y"}


def _plan(**extra: Any):
    d = json.loads(json.dumps(BASE_HOLD_PLAN))
    d.update(extra)
    return parse_plan_dict(d)


class MutableMockGit:
    def __init__(
        self,
        *,
        sha: str = SHA0,
        branch: str = "exp/stepb-20261213",
        dirty: bool = False,
        changed_files: list[str] | None = None,
        diff_text: str = "",
        tar_sha: str = TAR0_SHA,
        repo_dir: Path | None = None,
        ancestor_ok: bool = True,
    ) -> None:
        self.sha = sha
        self.branch = branch
        self.dirty = dirty
        self.changed_files = list(changed_files or [])
        self.diff_text = diff_text
        self.tar_sha = tar_sha
        self.repo_dir = repo_dir or Path.cwd()
        self.ancestor_ok = ancestor_ok

    def preflight_check(self, *, allow_dirty: bool = False, **kwargs: Any) -> GitSnapshotInfo:
        if self.dirty and not allow_dirty:
            raise RunnerError(ErrorClass.GUARDRAIL, "Working tree has uncommitted changes.", exit_code=ExitCode.GUARDRAIL)
        return GitSnapshotInfo(
            sha=self.sha,
            short=self.sha[:12],
            branch=self.branch,
            dirty=self.dirty,
            patch_path=None,
            patch_sha256=None,
        )

    def is_ancestor(self, ancestor_sha: str, descendant_sha: str = "HEAD") -> bool:
        return self.ancestor_ok

    def create_archive(self, dest_tar: Path) -> str:
        dest_tar.parent.mkdir(parents=True, exist_ok=True)
        dest_tar.write_bytes(f"tar-{self.sha}".encode("utf-8"))
        return self.tar_sha

    def diff_name_only(self, base_sha: str, head_sha: str = "HEAD") -> list[str]:
        return list(self.changed_files)

    def diff_commits(self, base_sha: str, head_sha: str = "HEAD") -> str:
        return self.diff_text


class HoldFakeOperator(RichFakeOperator):
    """Fake operator implementing Step B VM-side sentinels (pip freeze, editable check, GPU clean, artifacts clean)."""

    def __init__(
        self,
        *,
        pip_sha_seq: list[str] | None = None,
        editable_seq: list[str] | None = None,
        reinstall_rc: int = 0,
        gpu_clean_stdout: str = "GPU_CLEAN_CHECK=OK\n",
        clean_artifacts_stdout: str = "CLEAN_ARTIFACTS_OK\n",
        smoke_rc_seq: list[int] | None = None,
        session_alive_seq: list[bool] | None = None,
        **kw: Any,
    ) -> None:
        super().__init__(**kw)
        self.pip_sha_seq = list(pip_sha_seq if pip_sha_seq is not None else [PIP0_SHA, PIP1_SHA])
        self.editable_seq = list(editable_seq if editable_seq is not None else ["EDITABLE_CHECK=OK\n"])
        self.reinstall_rc = reinstall_rc
        self.gpu_clean_stdout = gpu_clean_stdout
        self.clean_artifacts_stdout = clean_artifacts_stdout
        self.smoke_rc_seq = list(smoke_rc_seq or [])
        self.session_alive_seq = list(session_alive_seq or [])
        self.uploaded_files: dict[str, str] = {}
        self.exec_log: list[str] = []

    def sessions(self) -> dict[str, Any]:
        if self.session_alive_seq:
            alive = self.session_alive_seq.pop(0)
            return {"sessions": [{"name": "mlr-stepb-exp-a1"}] if alive else [], "count": 1 if alive else 0}
        # Default: keep acquired sessions alive unless stopped
        active = [
            {"name": c["session"]}
            for c in self.acquire_calls
            if c["session"] not in self.stopped_sessions and c["priority"] != ["CPU"]
        ]
        return {"sessions": active, "count": len(active)}

    def exec_code(self, session: str, code: str, **kwargs: Any) -> dict[str, Any]:
        self.exec_log.append(code[:80])
        if "PIP_FREEZE_SHA256=" in code:
            sha = self.pip_sha_seq.pop(0) if self.pip_sha_seq else PIP1_SHA
            return {"stdout": f"PIP_FREEZE_SHA256={sha}\n", "returncode": 0}
        if "EDITABLE_CHECK=" in code:
            out = self.editable_seq.pop(0) if self.editable_seq else "EDITABLE_CHECK=OK\n"
            return {"stdout": out, "returncode": 0}
        if "GPU_CLEAN_CHECK=" in code:
            return {"stdout": self.gpu_clean_stdout, "returncode": 0}
        if "CLEAN_ARTIFACTS_OK" in code:
            return {"stdout": self.clean_artifacts_stdout, "returncode": 0}
        return super().exec_code(session, code, **kwargs)

    def upload_text_file(self, session: str, remote_path: str, content: str, **kwargs: Any) -> dict[str, Any]:
        self.uploaded_files[remote_path] = content
        return super().upload_text_file(session, remote_path, content, **kwargs)

    def job_wait(self, **kwargs: Any) -> dict[str, Any]:
        job = kwargs.get("job")
        if job == "mlr-smoke" and self.smoke_rc_seq:
            rc = self.smoke_rc_seq.pop(0)
            return {"state": "exited", "exit_code": rc, "log_tail": CKPT_TB if rc else "smoke ok"}
        if job == "mlr-reinstall-editable":
            return {"state": "exited", "exit_code": self.reinstall_rc}
        return super().job_wait(**kwargs)


def _ok_evidence_runner(cmd: str, **kw: Any) -> tuple[int, str, bool]:
    return 0, f"PASSED: {cmd}\n", False


def _clean_diff() -> str:
    return (
        "diff --git a/train/train_precip.py b/train/train_precip.py\n"
        "--- a/train/train_precip.py\n"
        "+++ b/train/train_precip.py\n"
        "@@ -99,3 +99,3 @@\n"
        "-    sd = ckpt['model']\n"
        "+    sd = ckpt['ema_model_state']\n"
    )


def _run_key() -> str:
    return f"stepb-exp-{SHA0[:12]}"


# ---------------------------------------------------------------- 1. Plan parsing & schema


def test_plan_parses_hold_fields_and_step_code_paths() -> None:
    p = _plan(hold_timeout_min=15.0, hold_min_provision_s=120.0)
    assert p.on_step_fail == "hold"
    assert p.hold_timeout_min == 15.0
    assert p.hold_min_provision_s == 120.0
    assert p.steps[0].code_paths == ("scripts/sync.py",)
    assert p.steps[1].code_paths == ()
    d = p.to_dict()
    assert d["on_step_fail"] == "hold" and d["hold_timeout_min"] == 15.0
    assert d["steps"][0]["code_paths"] == ["scripts/sync.py"]
    assert "code_paths" not in d["steps"][1]

    # Legacy plan defaults: teardown, to_dict omits hold keys, zero extra warnings
    legacy = parse_plan_dict(
        {
            "task": "legacy-exp",
            "gpu_priority": ["A100"],
            "cu_budget": 40.0,
            "max_gpu_hours": 4.0,
            "steps": [{"id": "s1", "kind": "train", "io": "overlap", "cmd": "python t.py"}],
        }
    )
    assert legacy.on_step_fail == "teardown"
    assert "on_step_fail" not in legacy.to_dict()
    assert "hold_timeout_min" not in legacy.to_dict()
    assert collect_plan_warnings(legacy) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"on_step_fail": "pause"},
        {"hold_timeout_min": 0},
        {"hold_timeout_min": 16},
        {"hold_min_provision_s": -5},
    ],
)
def test_plan_rejects_invalid_hold_settings(extra: dict[str, Any]) -> None:
    with pytest.raises(RunnerError) as ei:
        _plan(**extra)
    assert ei.value.error_class == ErrorClass.USAGE


# ---------------------------------------------------------------- 2. Hold eligibility & redlines


def _base_elig_kwargs(**overrides: Any) -> dict[str, Any]:
    kw: dict[str, Any] = {
        "on_step_fail": "hold",
        "hold_timeout_min": 10.0,
        "hold_min_provision_s": 300.0,
        "holds_used": 0,
        "gpu": "A100",
        "provisioning_s": 60.0,
        "cu_budget": 60.0,
        "consumed_cu": 5.0,
        "own_rate_per_hr": 9.59,
        "min_account_balance": 50.0,
        "last_balance": 200.0,
        "account_delta_cap": 100.0,
        "account_delta": 10.0,
        "attempt_elapsed_h": 0.5,
        "max_gpu_hours": 6.0,
        "session_max_hours": 23.3,
        "cu_tripped": False,
        "abort_exists": False,
        "session_alive": True,
        "failure_exit_code": 1,
        "failure_tail": CKPT_TB,
        "listener_ok": True,
    }
    kw.update(overrides)
    return kw


def test_hold_eligibility_and_all_never_hold_redlines(tmp_path: Path) -> None:
    ok, _ = evaluate_hold_eligibility(**_base_elig_kwargs())
    assert ok

    # L4 passes if provisioning_s >= hold_min_provision_s
    assert evaluate_hold_eligibility(**_base_elig_kwargs(gpu="L4", provisioning_s=305.0))[0]
    assert not evaluate_hold_eligibility(**_base_elig_kwargs(gpu="L4", provisioning_s=120.0))[0]

    # Every redline forces teardown
    for override, expected_substr in [
        ({"on_step_fail": "teardown"}, "teardown"),
        ({"hold_timeout_min": 20.0}, "outside"),
        ({"holds_used": 1}, "max holds"),
        ({"abort_exists": True}, "ABORT"),
        ({"cu_tripped": True}, "tripped"),
        ({"session_alive": False}, "not alive"),
        ({"failure_exit_code": 75}, "exit code 75"),
        ({"failure_exit_code": 78}, "exit code 78"),
        ({"failure_tail": "CUDA error: device-side assert triggered"}, "CUDA"),
        ({"failure_tail": "Xid 79: GPU has fallen off the bus"}, "CUDA"),
        ({"attempt_elapsed_h": 5.9, "max_gpu_hours": 6.0}, "wall-clock"),
        ({"consumed_cu": 59.0, "cu_budget": 60.0}, "remaining CU"),
        ({"last_balance": 51.0, "min_account_balance": 50.0}, "min_account_balance"),
        ({"account_delta": 99.0, "account_delta_cap": 100.0}, "account_delta_cap"),
        ({"gpu": "T4", "provisioning_s": 60.0}, "low-scarcity"),
        ({"listener_ok": False}, "wait-event"),
    ]:
        allowed, reason = evaluate_hold_eligibility(**_base_elig_kwargs(**override))
        assert not allowed, f"expected deny for {override}, got allowed"
        assert expected_substr.lower() in reason.lower(), (override, reason)

    # hold_listener_alive requires HOLDING in listener's `until`
    write_listener_heartbeat(tmp_path, "rk1", pid=os.getpid(), until=("DONE",), started_at="t", wall_fn=lambda: 100.0)
    assert not hold_listener_alive(tmp_path, "rk1", wall_fn=lambda: 105.0)
    write_listener_heartbeat(tmp_path, "rk2", pid=os.getpid(), until=("HOLDING", "DONE"), started_at="t", wall_fn=lambda: 100.0)
    assert hold_listener_alive(tmp_path, "rk2", wall_fn=lambda: 105.0)


# ---------------------------------------------------------------- 3. Gates 1, 3, 4, 5 unit tests


def test_gate1_relaxation_scan_catches_inline_and_multiline_and_ignores_removals() -> None:
    bad_diff = (
        "+++ b/train/train_precip.py\n"
        "-model.load_state_dict(sd, strict=False)\n"  # removed line: must NOT trigger
        "+model.load_state_dict(sd, strict=False)\n"
        "+try:\n"
        "+    foo()\n"
        "+except Exception:\n"
        "+    # silence\n"
        "+    pass\n"
        "+except ValueError: pass\n"
    )
    hits = scan_diff_relaxations(bad_diff)
    pats = {h["pattern"] for h in hits}
    assert "strict=False" in pats
    assert "except_pass_multiline" in pats
    assert "except_pass" in pats

    clean_only_removal = "+++ b/train/x.py\n-model.load_state_dict(sd, strict=False)\n+model.load_state_dict(sd, strict=True)\n"
    assert scan_diff_relaxations(clean_only_removal) == []


def test_gate3_dep_and_plan_files_and_gate5_config_files() -> None:
    assert find_forbidden_dependency_files(["train/a.py", "pyproject.toml", "uv.lock", "reqs/requirements-dev.txt"]) == [
        "pyproject.toml",
        "reqs/requirements-dev.txt",
        "uv.lock",
    ]
    assert find_forbidden_dependency_files(["custom.lock"], requirements_file="custom.lock") == ["custom.lock"]
    assert find_config_files_changed(["train/a.py", "configs/stage2.yaml", "sub/config/lr.json"]) == [
        "configs/stage2.yaml",
        "sub/config/lr.json",
    ]


def test_gate4_code_paths_conservative_default_and_explicit_scoping() -> None:
    p = _plan()
    # sync has code_paths=["scripts/sync.py"], train has empty code_paths (whole repo)
    steps_state = {"sync": {"status": "done"}, "train": {"status": "failed"}}
    # Modifying train/train_precip.py does NOT affect sync!
    assert find_affected_done_steps(
        steps=p.steps, steps_state=steps_state, changed_files=["train/train_precip.py"], restart_step_id="train"
    ) == []
    # Modifying scripts/sync.py DOES affect sync!
    assert find_affected_done_steps(
        steps=p.steps, steps_state=steps_state, changed_files=["scripts/sync.py"], restart_step_id="train"
    ) == ["sync"]

    # Conservative default: if step0 omits code_paths, ANY file change affects it
    p2 = parse_plan_dict(
        {
            "task": "cons-exp",
            "gpu_priority": ["A100"],
            "cu_budget": 50.0,
            "max_gpu_hours": 4.0,
            "steps": [
                {"id": "s0", "kind": "preprocess", "io": "overlap", "cmd": "python a.py"},
                {"id": "s1", "kind": "train", "io": "overlap", "cmd": "python b.py"},
            ],
        }
    )
    assert find_affected_done_steps(
        steps=p2.steps,
        steps_state={"s0": {"status": "done"}, "s1": {"status": "failed"}},
        changed_files=["train/b.py"],
        restart_step_id="s1",
    ) == ["s0"]


def test_validate_patch_gates_blocks_and_overrides() -> None:
    p = _plan()
    st_map = {"sync": {"status": "done"}, "train": {"status": "failed"}}

    # Empty diff blocked
    with pytest.raises(RunnerError) as e0:
        validate_patch_gates(changed_files=[], diff_text="", steps=p.steps, steps_state=st_map, restart_step_id="train")
    assert e0.value.details["gate"] == "empty_diff"

    # Plan file modified -> hard blocked
    with pytest.raises(RunnerError) as ep:
        validate_patch_gates(
            changed_files=["plans/stage2.toml"],
            diff_text="+cu_budget = 999\n",
            steps=p.steps,
            steps_state=st_map,
            restart_step_id="train",
            plan_rel_paths=["plans/stage2.toml"],
        )
    assert ep.value.details["gate"] == "plan_immutable"

    # Gate 3 dep file -> hard blocked
    with pytest.raises(RunnerError) as e3:
        validate_patch_gates(
            changed_files=["train/a.py", "uv.lock"],
            diff_text="+x\n",
            steps=p.steps,
            steps_state=st_map,
            restart_step_id="train",
        )
    assert e3.value.details["gate"] == "env_drift"

    # Gate 5 config -> blocked without flag, allowed with --allow-config-change
    with pytest.raises(RunnerError) as e5:
        validate_patch_gates(
            changed_files=["configs/stage2.yaml"],
            diff_text="+lr: 1e-4\n",
            steps=p.steps,
            steps_state=st_map,
            restart_step_id="train",
        )
    assert e5.value.details["gate"] == "config_change"
    res5 = validate_patch_gates(
        changed_files=["configs/stage2.yaml"],
        diff_text="+lr: 1e-4\n",
        steps=p.steps,
        steps_state=st_map,
        restart_step_id="train",
        allow_config_change=True,
    )
    assert res5["config_files_changed"] == ["configs/stage2.yaml"]

    # Gate 4 mixed revisions -> blocked without flag, allowed with --allow-mixed-revisions
    with pytest.raises(RunnerError) as e4:
        validate_patch_gates(
            changed_files=["scripts/sync.py"],
            diff_text="+x = 1\n",
            steps=p.steps,
            steps_state=st_map,
            restart_step_id="train",
        )
    assert e4.value.details["gate"] == "mixed_code_revisions"
    res4 = validate_patch_gates(
        changed_files=["scripts/sync.py"],
        diff_text="+x = 1\n",
        steps=p.steps,
        steps_state=st_map,
        restart_step_id="train",
        allow_mixed_revisions=True,
    )
    assert res4["affected_done_steps"] == ["sync"]

    # Gate 1 relaxation -> blocked without --i-know, allowed with --i-know
    with pytest.raises(RunnerError) as e1:
        validate_patch_gates(
            changed_files=["train/a.py"],
            diff_text="+++ b/train/a.py\n+model.load_state_dict(sd, strict=False)\n",
            steps=p.steps,
            steps_state=st_map,
            restart_step_id="train",
        )
    assert e1.value.details["gate"] == "relaxation_pattern"
    res1 = validate_patch_gates(
        changed_files=["train/a.py"],
        diff_text="+++ b/train/a.py\n+model.load_state_dict(sd, strict=False)\n",
        steps=p.steps,
        steps_state=st_map,
        restart_step_id="train",
        i_know=True,
    )
    assert res1["relaxation_warnings"][0]["pattern"] == "strict=False"


def test_gate2_clean_failed_artifacts_script_actually_cleans_real_dirs(tmp_path: Path) -> None:
    import time as _time

    out_dir = tmp_path / "out"
    scratch_dir = tmp_path / "scratch"
    ckpt_dir = tmp_path / "ckpt"
    smoke_dir = tmp_path / "smoke"
    for d in (out_dir / "steps", out_dir / "results", scratch_dir, ckpt_dir, smoke_dir):
        d.mkdir(parents=True, exist_ok=True)

    now = _time.time()
    (scratch_dir / "rev0_cache.bin").write_bytes(b"stale")
    (smoke_dir / "smoke.out").write_text("stale", encoding="utf-8")
    (out_dir / "steps" / "sync.json").write_text("{}", encoding="utf-8")
    (out_dir / "steps" / "train.json").write_text("{}", encoding="utf-8")
    (out_dir / "results" / "sync_ok.json").write_text("keep", encoding="utf-8")
    (out_dir / "results" / "partial_train.json").write_text("drop", encoding="utf-8")
    # Preserved step's best ckpt (even if brand-new!) MUST NEVER be deleted!
    preserved_best = ckpt_dir / "sync_best.pt"
    preserved_best.write_bytes(b"keep-best")
    os.utime(preserved_best, (now - 1.0, now - 1.0))
    # Earlier-attempt rev0 ckpt belonging to reset step `train` (old mtime!) MUST be deleted via step glob (O3a)!
    old_rev0_train = ckpt_dir / "train_attempt1_step100.pt"
    old_rev0_train.write_bytes(b"drop-old-rev0")
    os.utime(old_rev0_train, (now - 7200.0, now - 7200.0))
    # Generic recent non-best ckpt (`last.pt`) MUST be deleted via VM-relative age (#461 #3)!
    generic_recent = ckpt_dir / "last.pt"
    generic_recent.write_bytes(b"drop-recent")
    os.utime(generic_recent, (now - 5.0, now - 5.0))
    # Old unrelated ckpt outside max_age_s kept
    old_unrelated = ckpt_dir / "prior_step50.pt"
    old_unrelated.write_bytes(b"keep-old")
    os.utime(old_unrelated, (now - 3600.0, now - 3600.0))
    (ckpt_dir / "partial.tmp").write_bytes(b"drop")

    script = build_clean_failed_artifacts_script(
        out_dir=str(out_dir),
        scratch_dir=str(scratch_dir),
        ckpt_dir=str(ckpt_dir),
        smoke_dir=str(smoke_dir),
        reset_step_ids=["train"],
        preserved_output_rels=["results/sync_ok.json"],
        wipe_all_ckpt=False,
        reset_ckpt_globs=["*train*"],
        preserved_ckpt_globs=["*sync*"],
        ckpt_max_age_s=60.0,
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0 and "CLEAN_ARTIFACTS_OK" in proc.stdout
    assert list(scratch_dir.iterdir()) == []
    assert not smoke_dir.exists()
    assert (out_dir / "steps" / "sync.json").exists()
    assert not (out_dir / "steps" / "train.json").exists()
    assert (out_dir / "results" / "sync_ok.json").exists()
    assert not (out_dir / "results" / "partial_train.json").exists()
    assert preserved_best.exists()
    assert not old_rev0_train.exists()
    assert not generic_recent.exists()
    assert old_unrelated.exists()
    assert not (ckpt_dir / "partial.tmp").exists()


# ---------------------------------------------------------------- 4. End-to-End Orchestrator Flows (A')


def test_e2e_step_fail_hold_patch_resume_same_vm_and_audit_schemas(tmp_path: Path) -> None:
    """Full Architecture A' happy path: Step 0 done -> Step 1 fails twice (fast-fail) -> HOLDING ->
    host submits Commit-Only patch -> same A100 applies patch -> Step 1 succeeds -> DONE -> all schemas valid!
    """
    plan = _plan()
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files=dict(DRIVE))
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[
            {"state": "exited", "exit_code": 0},  # sync (done on SHA0)
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # train attempt 1 (SHA0)
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # train attempt 2 -> fast-fail -> HOLDING
            {"state": "exited", "exit_code": 0},  # train attempt 1 (SHA1 after hot-patch) -> DONE!
        ],
        usage_script=[
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # stage0_start
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # stage0_end
            {"balance": 1000.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 999.0, "rate_per_hr": 9.59, "active_assignments": 1},  # hold budget check
            {"balance": 998.0, "rate_per_hr": 0.0, "active_assignments": 0},  # teardown settle
            {"balance": 998.0, "rate_per_hr": 0.0, "active_assignments": 0},  # teardown settle stable
        ],
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    patched_once = [False]
    t = [0.0]

    def clock() -> float:
        return t[0]

    def sleep(s: float) -> None:
        t[0] += max(s, 5.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not patched_once[0]:
            st = StateStore.load(sp)
            if st.state == RunState.HOLDING:
                patched_once[0] = True
                # Simulate developer/agent committing fix on same exp/* branch and calling `patch`
                patch_git = MutableMockGit(
                    sha=SHA1,
                    branch=git_run.branch,
                    changed_files=["train/train_precip.py"],
                    diff_text=_clean_diff(),
                    tar_sha=TAR1_SHA,
                    repo_dir=tmp_path,
                )
                sub = prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=patch_git,
                    bridge=bridge,
                    plan=plan,
                    test_cmd="uv run pytest -q",
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )
                assert sub["submitted"] is True

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    # Same single A100 VM reused — NEVER re-acquired!
    assert len(op.acquire_calls) == 1
    assert len(op.stopped_sessions) == 1
    assert patched_once[0]

    # Verify state history, commit audit, code_revisions, mixed_code_revisions, and schema validity
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    validate_against_schema(st.data, "run_state.schema.json")
    states = [h["state"] for h in st.data["state_history"]]
    assert states == ["INIT", "PREFLIGHT", "STAGE0", "ACQUIRING", "PROVISIONING", "RUNNING", "HOLDING", "RUNNING", "COLLECTING", "TEARDOWN", "DONE"]
    assert st.data["commit"]["initial_sha"] == SHA0
    assert st.data["commit"]["sha"] == SHA1
    assert len(st.data["code_revisions"]) == 2
    assert st.data["code_revisions"][0]["sha"] == SHA0
    assert st.data["code_revisions"][0]["pip_freeze_sha256"] == PIP0_SHA
    assert st.data["code_revisions"][1]["sha"] == SHA1
    assert st.data["code_revisions"][1]["pip_freeze_sha256"] == PIP1_SHA
    assert st.data["code_revisions"][1]["evidence"]["test"]["exit_code"] == 0
    assert st.data["code_revisions"][1]["evidence"]["smoke"]["exit_code"] == 0
    assert not st.data.get("mixed_code_revisions", False)
    assert st.data["steps"]["sync"]["code_sha"] == SHA0
    assert st.data["steps"]["train"]["code_sha"] == SHA1
    assert st.data["hold"]["holds_used"] == 1 and st.data["hold"]["resolution"] == "patched"

    # Verify MLR_CODE_SHA was updated on the re-launched train step
    train_launches = [j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]
    assert train_launches[0]["env"]["MLR_CODE_SHA"] == SHA0
    assert train_launches[-1]["env"]["MLR_CODE_SHA"] == SHA1
    assert train_launches[-1]["env"]["MLR_CODE_REV"] == "1"

    # Verify hot_patch_1.diff was uploaded to VM outputs/scripts/
    assert f"/content/mlr/out/{run_key}/scripts/hot_patch_1.diff" in op.uploaded_files
    assert "ema_model_state" in op.uploaded_files[f"/content/mlr/out/{run_key}/scripts/hot_patch_1.diff"]

    # Verify manifest_meta uploaded for --build-manifest passes manifest.schema.json
    manifest_meta = json.loads(op.uploaded_files["/content/mlr/manifest_meta.json"])
    validate_against_schema(manifest_meta, "manifest.schema.json")
    assert manifest_meta["commit"]["initial_sha"] == SHA0
    assert manifest_meta["commit"]["sha"] == SHA1
    assert len(manifest_meta["commit"]["code_revisions"]) == 2
    assert manifest_meta["commit"]["mixed_code_revisions"] is False
    assert manifest_meta["env"]["pip_freeze_sha256"] == PIP1_SHA
    assert {s["id"]: s["code_sha"] for s in manifest_meta["steps"]} == {"sync": SHA0, "train": SHA1}

    # Verify every cu_ledger.jsonl line validates against cu_ledger.schema.json
    ledger_lines = (tmp_path / "runs" / run_key / "cu_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in ledger_lines if line.strip()]
    for ev in events:
        validate_against_schema(ev, "cu_ledger.schema.json")
    ev_names = [e["event"] for e in events]
    assert "hold_start" in ev_names and "hot_patch" in ev_names and "hold_end" in ev_names


def test_e2e_max_one_hold_per_run_denies_second_hold(tmp_path: Path) -> None:
    """After using the single allowed hold (max=1), a second step failure tears down immediately."""
    plan = _plan(
        steps=[
            {"id": "s1", "kind": "train", "io": "overlap", "cmd": "python a.py", "code_paths": ["a.py"], "max_retries": 0},
            {"id": "s2", "kind": "eval", "io": "overlap", "cmd": "python b.py", "max_retries": 0},
        ]
    )
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files=dict(DRIVE))
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # s1 fails -> HOLDING (hold #1)
            {"state": "exited", "exit_code": 0},  # s1 succeeds after patch
            {"state": "exited", "exit_code": 1, "log_tail": "KeyError: 'eval_key'\n"},  # s2 fails -> must NOT hold again
        ],
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    patched = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += max(s, 5.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not patched[0]:
            st = StateStore.load(sp)
            if st.state == RunState.HOLDING:
                patched[0] = True
                prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=MutableMockGit(
                        sha=SHA1,
                        branch=git_run.branch,
                        changed_files=["a.py"],
                        diff_text="+++ b/a.py\n+x = 1\n",
                        tar_sha=TAR1_SHA,
                        repo_dir=tmp_path,
                    ),
                    bridge=bridge,
                    plan=plan,
                    test_cmd="pytest",
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["holds_used"] == 1
    assert "max holds" in (st.data["hold"].get("rejected_reason") or "").lower()
    assert len(op.stopped_sessions) == 1


def test_e2e_vm_smoke_failure_holds_patches_and_continues_large_pull(tmp_path: Path) -> None:
    """VM smoke failure during PROVISIONING enters HOLDING, accepts hot-patch, re-runs smoke, pulls big input, and finishes DONE."""
    plan = _plan(
        smoke={"local_cmd": "python smoke.py", "vm_cmd": "python vm_smoke.py", "vm_inputs": ["ckpts"]},
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python train.py", "max_retries": 0}],
    )
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files=dict(DRIVE))
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        smoke_rc_seq=[1, 0],  # 1st vm smoke fails -> HOLDING; 2nd passes after patch!
        progress_script=[{"state": "exited", "exit_code": 0}],
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    patched = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += max(s, 5.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not patched[0]:
            st = StateStore.load(sp)
            if st.state == RunState.HOLDING:
                patched[0] = True
                prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=MutableMockGit(
                        sha=SHA1,
                        branch=git_run.branch,
                        changed_files=["train/train_precip.py"],
                        diff_text=_clean_diff(),
                        tar_sha=TAR1_SHA,
                        repo_dir=tmp_path,
                    ),
                    bridge=bridge,
                    plan=plan,
                    test_cmd="pytest",
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    assert len(op.acquire_calls) == 1  # Same A100 kept!
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    states = [h["state"] for h in st.data["state_history"]]
    assert ["PROVISIONING", "HOLDING", "PROVISIONING", "RUNNING"] == states[4:8]
    # Big input pulled after patched VM smoke passed
    assert any(c[0] == "pull" and c[1].get("dest_vm") == "/content/mlr/inputs/big" for c in bridge.calls)


def test_e2e_hold_timeout_monotonic_and_wall_clock_sleep_jump(tmp_path: Path) -> None:
    """Both monotonic timeout and Windows host-sleep wall-clock jump (max(dt_mono, dt_iso)) tear down cleanly."""
    plan = _plan(hold_timeout_min=5.0, steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}])
    run_key = _run_key()

    # Case A: wall-clock jumps +6 minutes (simulated Windows sleep) while monotonic barely moved (+1s)
    mono = [0.0]
    wall_base = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    wall = [wall_base]
    polls = [0]

    def sleep(s: float) -> None:
        polls[0] += 1
        mono[0] += 1.0
        if polls[0] >= 2:
            wall[0] = wall_base + timedelta(minutes=6)

    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[{"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}],
    )
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: mono[0],
        wall_now_fn=lambda: wall[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert op.stopped_sessions == ["mlr-stepb-exp-a1"]
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["resolution"] == "timeout"
    assert st.data["hold"]["active"] is False


def test_e2e_release_command_immediately_exits_hold_and_tears_down(tmp_path: Path) -> None:
    plan = _plan(steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}])
    run_key = _run_key()
    released = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += 1.0
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not released[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                released[0] = True
                res_rel = submit_release(run_key=run_key, state_root=tmp_path, reason="cannot fix in 10m")
                assert res_rel["submitted"] is True

    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[{"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}],
    )
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert op.stopped_sessions == ["mlr-stepb-exp-a1"]
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["resolution"] == "released"


def test_e2e_budget_floor_trip_during_hold_aborts_immediately(tmp_path: Path) -> None:
    plan = _plan(
        cu_budget=60.0,
        min_account_balance=50.0,
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}],
    )
    run_key = _run_key()

    class LowBalOp(HoldFakeOperator):
        def acquire(self, **kwargs: Any) -> dict[str, Any]:
            r = super().acquire(**kwargs)
            r["usage_before"] = {"balance": 60.0, "rate_per_hr": 0.0, "active_assignments": 0}
            r["usage_after"] = {"balance": 60.0, "rate_per_hr": 9.59, "active_assignments": 1}
            return r

    op = LowBalOp(
        gpu_sequence=["A100"],
        progress_script=[{"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}],
        usage_script=[
            {"balance": 60.0, "rate_per_hr": 0.0, "active_assignments": 0},  # preflight
            {"balance": 60.0, "rate_per_hr": 0.0, "active_assignments": 0},  # stage0_start
            {"balance": 60.0, "rate_per_hr": 0.0, "active_assignments": 0},  # stage0_end
            {"balance": 60.0, "rate_per_hr": 0.0, "active_assignments": 0},  # acquire_start
            {"balance": 49.0, "rate_per_hr": 9.59, "active_assignments": 1},  # hold poll -> 11 CU (<60 budget) but bal=49 <= 50 floor!
            {"balance": 49.0, "rate_per_hr": 0.0, "active_assignments": 0},
            {"balance": 49.0, "rate_per_hr": 0.0, "active_assignments": 0},
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda root, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "ABORTED"
    assert op.stopped_sessions == ["mlr-stepb-exp-a1"]
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["resolution"] == "budget_tripped"
    assert "min_account_balance" in str(st.data["cu"].get("trip_reason") or "")


def test_e2e_gate6_dirty_gpu_and_gate3_non_editable_fail_closed(tmp_path: Path) -> None:
    """Gate 6 (GPU busy) and Gate 3 (non-editable site-packages that fails offline reinstall) both abort patch & tear down."""
    for label, op_kw, err_substr in [
        ("gpu_busy", {"gpu_clean_stdout": "GPU_CLEAN_CHECK=BUSY:999,python,4096\n"}, "Gate 6"),
        (
            "non_editable",
            {"editable_seq": ["EDITABLE_CHECK=NON_EDITABLE:pkg:/venv/site-packages/pkg\n"], "reinstall_rc": 1},
            "Gate 3",
        ),
    ]:
        root = tmp_path / label
        plan = _plan(steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}])
        run_key = _run_key()
        bridge = RichFakeBridge(existing_files=dict(DRIVE))
        op = HoldFakeOperator(
            gpu_sequence=["A100"],
            progress_script=[{"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}],
            **op_kw,
        )
        git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=root)
        submitted = [False]
        t = [0.0]

        def sleep(s: float, _root=root, _bridge=bridge, _plan=plan, _git=git_run, _sub=submitted, _t=t) -> None:
            _t[0] += 1.0
            sp = _root / "runs" / run_key / "run_state.json"
            if sp.is_file() and not _sub[0]:
                if StateStore.load(sp).state == RunState.HOLDING:
                    _sub[0] = True
                    prepare_and_submit_patch(
                        run_key=run_key,
                        state_root=_root,
                        git=MutableMockGit(
                            sha=SHA1,
                            branch=_git.branch,
                            changed_files=["train/train_precip.py"],
                            diff_text=_clean_diff(),
                            tar_sha=TAR1_SHA,
                            repo_dir=_root,
                        ),
                        bridge=_bridge,
                        plan=_plan,
                        test_cmd="pytest",
                        local_runner=_ok_evidence_runner,
                        wait_timeout_s=0.0,
                    )

        orch = RunOrchestrator(
            operator=op,  # type: ignore[arg-type]
            bridge=bridge,  # type: ignore[arg-type]
            git=git_run,  # type: ignore[arg-type]
            state_root=root,
            poll_interval_s=0.0,
            settle_poll_s=0.0,
            hold_poll_interval_s=0.0,
            sleep_fn=sleep,
            clock_fn=lambda _t=t: _t[0],
            local_smoke_runner=_ok_evidence_runner,
            listener_check=lambda r, rk: True,
        )
        res = orch.run(plan)
        assert res["state"] == "FAILED", label
        assert op.stopped_sessions == ["mlr-stepb-exp-a1"]
        st = StateStore.load(root / "runs" / run_key / "run_state.json")
        assert st.data["hold"]["resolution"] == "patch_failed"
        assert err_substr in (st.data["hold"].get("patch_error") or "")


def test_e2e_from_step_reruns_affected_done_step_cleanly(tmp_path: Path) -> None:
    """When patch touches done step0's code_paths and passes --from-step sync, both sync and train re-run cleanly on SHA1."""
    plan = _plan()
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files=dict(DRIVE))
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[
            {"state": "exited", "exit_code": 0},  # sync (SHA0)
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # train attempt 1
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # train attempt 2 -> HOLDING
            {"state": "exited", "exit_code": 0},  # sync re-run (SHA1)
            {"state": "exited", "exit_code": 0},  # train re-run (SHA1)
        ],
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    submitted = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += 5.0
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not submitted[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                submitted[0] = True
                prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=MutableMockGit(
                        sha=SHA1,
                        branch=git_run.branch,
                        changed_files=["scripts/sync.py", "train/train_precip.py"],
                        diff_text=_clean_diff(),
                        tar_sha=TAR1_SHA,
                        repo_dir=tmp_path,
                    ),
                    bridge=bridge,
                    plan=plan,
                    test_cmd="pytest",
                    from_step="sync",
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda r, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["steps"]["sync"]["code_sha"] == SHA1
    assert st.data["steps"]["train"]["code_sha"] == SHA1
    assert not st.data.get("mixed_code_revisions", False)


# ---------------------------------------------------------------- 5. Sweep & crashed HOLDING resume


def test_sweep_reaps_expired_holding_and_resume_tears_down_crashed_hold(tmp_path: Path) -> None:
    plan = _plan()
    run_key = _run_key()
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task=plan.task,
        commit_sha=SHA0,
        commit_short=SHA0[:12],
        branch="exp/stepb",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["A100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["sync", "train"],
    )
    st.transition(RunState.PREFLIGHT)
    st.transition(RunState.ACQUIRING)
    st.transition(RunState.PROVISIONING)
    st.transition(RunState.RUNNING)
    st.data["current"] = {"attempt": 1, "session": "mlr-stepb-exp-a1", "gpu": "A100", "run_id": run_key}
    st.data["attempts"] = [
        {
            "attempt": 1,
            "session": "mlr-stepb-exp-a1",
            "gpu": "A100",
            "acquired_at": utc_now_iso(),
            "released_at": None,
            "end_reason": None,
            "cu_before": 500.0,
            "cu_after": None,
            "official_rate_per_hr": 9.59,
        }
    ]
    # Fresh heartbeat, NOT expired -> sweep must protect it
    future_exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.data["hold"] = {"active": True, "expires_at": future_exp, "holds_used": 1}
    st.transition(RunState.HOLDING)

    op = HoldFakeOperator(live_sessions=[{"name": "mlr-stepb-exp-a1"}])
    sw1 = sweep_orphans(operator=op, state_root=tmp_path)  # type: ignore[arg-type]
    assert "mlr-stepb-exp-a1" in sw1["excluded_active_sessions"]
    assert sw1["mlr"]["stopped"] == []

    # O1: Expired HOLDING with ALIVE owner PID (e.g. actively applying hot-patch) MUST be protected!
    past_exp = (datetime.now(timezone.utc) - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    st.data["hold"]["expires_at"] = past_exp
    st.data["hold"]["applying"] = True
    st.touch_heartbeat(save=True)  # lock.pid == os.getpid() (alive!)
    sw_alive = sweep_orphans(operator=op, state_root=tmp_path)  # type: ignore[arg-type]
    assert "mlr-stepb-exp-a1" in sw_alive["excluded_active_sessions"]
    assert sw_alive["mlr"]["stopped"] == []

    # O1: Expired HOLDING with DEAD owner PID (even if heartbeat is fresh!) MUST be reaped immediately!
    st.data["lock"]["pid"] = 99999999
    st.save()
    sw2 = sweep_orphans(operator=op, state_root=tmp_path)  # type: ignore[arg-type]
    assert "mlr-stepb-exp-a1" not in sw2["excluded_active_sessions"]
    assert "mlr-stepb-exp-a1" in sw2["mlr"]["stopped"]

    # Resume on a crashed HOLDING state safely tears down -> FAILED
    op2 = HoldFakeOperator()
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op2,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan, resume_state=StateStore.load(sp), force_resume=True)
    assert res["state"] == "FAILED"
    assert op2.stopped_sessions == ["mlr-stepb-exp-a1"]
    assert StateStore.load(sp).data["hold"]["resolution"] == "crashed_hold_teardown"


# ---------------------------------------------------------------- 6. Real mlr_step.py + manifest verify + CLI


def test_real_mlr_step_code_sha_and_manifest_verify(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    code_dir = tmp_path / "code"
    code_dir.mkdir(parents=True)
    script_path = Path(__file__).resolve().parents[1] / "src" / "colab_ml_runner" / "remote" / "mlr_step.py"
    env = {**os.environ, "MLR_CODE_SHA": SHA1, "MLR_CODE_REV": "1"}
    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--step-id",
            "train",
            "--cmd",
            f'"{sys.executable}" -c "import os; open(os.environ[\'MLR_OUT\'] + \'/results/m.json\', \'w\').write(\'{{\\\"ok\\\": true}}\')"',
            "--cwd",
            str(code_dir),
            "--out-dir",
            str(out_dir),
            "--ckpt-dir",
            str(tmp_path / "ckpt"),
            "--run-id",
            "demo-112233445566",
            "--attempt",
            "1",
            "--gpu",
            "CPU",
            "--session",
            "mlr-demo-a1",
            "--io-policy",
            "overlap",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    marker = json.loads((out_dir / "steps" / "train.json").read_text(encoding="utf-8"))
    validate_against_schema(marker, "step_marker.schema.json")
    assert marker["code_sha"] == SHA1
    assert marker["env"]["MLR_CODE_SHA"] == SHA1

    (out_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (out_dir / "scripts" / "plan.toml").write_text("task='demo'\n", encoding="utf-8")
    (out_dir / "scripts" / "commands.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (out_dir / "scripts" / "hot_patch_1.diff").write_text(_clean_diff(), encoding="utf-8")
    manifest = build_manifest(
        output_dir=out_dir,
        run_id="demo-112233445566",
        run_key="demo-aabbccddeeff",
        task="demo",
        status="done",
        created_at=utc_now_iso(),
        finished_at=utc_now_iso(),
        commit={
            "sha": SHA1,
            "initial_sha": SHA0,
            "branch": "exp/demo",
            "dirty": False,
            "patch_sha256": None,
            "code_snapshot_sha256": TAR1_SHA,
            "code_revisions": [
                {"rev": 0, "sha": SHA0, "pip_freeze_sha256": PIP0_SHA},
                {"rev": 1, "sha": SHA1, "pip_freeze_sha256": PIP1_SHA},
            ],
            "mixed_code_revisions": False,
        },
        gpu={
            "requested_priority": ["A100"],
            "acquired": "A100",
            "nvidia_smi_name": "NVIDIA A100",
            "driver": "550",
            "cuda": "12.4",
            "gpu_history": ["A100"],
        },
        env={"python": "3.12.3", "pip_freeze_sha256": PIP1_SHA, "snapshot": None},
        inputs=[],
        steps=[
            {"id": "train", "status": "done", "attempts": 1, "io_policy": "overlap", "io_quiet_verified": False, "code_sha": SHA1}
        ],
        cu={
            "before": 500.0,
            "after": 498.0,
            "consumed": 2.0,
            "wall_hours": 0.2,
            "official_rate_per_hr": 9.59,
            "actual_cu_per_hr": 10.0,
            "delta_pct": 4.2,
            "contaminated": False,
        },
    )
    validate_against_schema(manifest, "manifest.schema.json")
    v = verify_output_dir(out_dir)
    assert v["ok"] is True


def test_cli_release_status_and_atomic_request_claim(tmp_path: Path) -> None:
    run_key = "cli-hold-aabbccddeeff"
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task="cli-hold",
        commit_sha=SHA0,
        commit_short=SHA0[:12],
        branch="exp/cli",
        dirty=False,
        patch_sha256=None,
        plan_sha256="f" * 64,
        gpu_priority=["A100"],
        cu_budget=50.0,
        max_gpu_hours=4.0,
        step_ids=["train"],
    )
    st.transition(RunState.PREFLIGHT)
    st.transition(RunState.ACQUIRING)
    st.transition(RunState.PROVISIONING)
    st.transition(RunState.RUNNING)
    st.data["hold"] = {"active": True, "holds_used": 1, "step_id": "train"}
    st.data["code_revisions"] = [{"rev": 0, "sha": SHA0}]
    st.transition(RunState.HOLDING)

    runner = CliRunner()
    res_status = runner.invoke(app, ["status", run_key, "--state-dir", str(tmp_path), "--json"])
    assert res_status.exit_code == 0, res_status.output
    status_payload = json.loads(res_status.output.strip())
    assert status_payload["data"]["state"] == "HOLDING"
    assert status_payload["data"]["hold"]["active"] is True
    assert status_payload["data"]["code_revisions"][0]["sha"] == SHA0

    res_rel = runner.invoke(app, ["release", run_key, "--reason", "manual stop", "--state-dir", str(tmp_path), "--json"])
    assert res_rel.exit_code == 0, res_rel.output
    rel_payload = json.loads(res_rel.output.strip())
    assert rel_payload["ok"] is True and rel_payload["data"]["submitted"] is True

    # Atomic claim consumes request file once and second claim returns (False, None)
    req_path = sp.parent / RELEASE_REQUEST_FILENAME
    claimed1, body1 = claim_request_file(req_path)
    claimed2, body2 = claim_request_file(req_path)
    assert claimed1 and body1 is not None and body1["reason"] == "manual stop"
    assert not claimed2 and body2 is None

    # Corrupt request file is cleanly surfaced as _corrupt without raising
    bad_path = sp.parent / PATCH_REQUEST_FILENAME
    bad_path.write_text("{not-json", encoding="utf-8")
    c_bad, b_bad = claim_request_file(bad_path)
    assert c_bad and b_bad is not None and b_bad.get("_corrupt") is True


def test_e2e_unattended_no_listener_never_holds_and_tears_down(tmp_path: Path) -> None:
    """Even with on_step_fail='hold', unattended runs without an active wait-event listener immediately tear down."""
    plan = _plan(steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}])
    run_key = _run_key()
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        progress_script=[{"state": "exited", "exit_code": 1, "log_tail": CKPT_TB}],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        local_smoke_runner=_ok_evidence_runner,
        # Uses REAL hold_listener_alive -> no wait-event listener running!
    )
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert op.stopped_sessions == ["mlr-stepb-exp-a1"]
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert "HOLDING" not in [h["state"] for h in st.data["state_history"]]
    assert "wait-event" in (st.data["hold"].get("rejected_reason") or "").lower()


def test_e2e_session_preempted_during_unpatched_hold_stops_without_reacquire(tmp_path: Path) -> None:
    """#462 O4: Session lost during HOLDING before any patch applied stops cleanly (does NOT re-acquire buggy code)."""
    plan = _plan(steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}])
    run_key = _run_key()
    op = HoldFakeOperator(
        gpu_sequence=["A100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # attempt 1 fails -> HOLDING
        ],
        session_alive_seq=[False],  # session disappears during HOLDING poll
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda r, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "FAILED"
    assert len(op.acquire_calls) == 1  # Never wasted another GPU on unpatched code!
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["resolution"] == "preempted"
    assert "COLLECTING" not in [h["state"] for h in st.data["state_history"]]


def test_e2e_non_editable_reinstall_succeeds_and_mixed_revisions_stamped(tmp_path: Path) -> None:
    """Gate 3 auto offline editable reinstall recovers cleanly; Gate 4 --allow-mixed-revisions stamps manifest."""
    plan = _plan()
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files=dict(DRIVE))
    op = HoldFakeOperator(
        gpu_sequence=["A100"],
        editable_seq=["EDITABLE_CHECK=NON_EDITABLE:pkg:/venv/site-packages/pkg\n", "EDITABLE_CHECK=OK\n"],
        reinstall_rc=0,
        progress_script=[
            {"state": "exited", "exit_code": 0},  # sync (SHA0)
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # fast-fail -> HOLDING
            {"state": "exited", "exit_code": 0},  # train succeeds (SHA1)
        ],
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    submitted = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += 5.0
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not submitted[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                submitted[0] = True
                prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=MutableMockGit(
                        sha=SHA1,
                        branch=git_run.branch,
                        changed_files=["scripts/sync.py", "train/train_precip.py"],
                        diff_text=_clean_diff(),
                        tar_sha=TAR1_SHA,
                        repo_dir=tmp_path,
                    ),
                    bridge=bridge,
                    plan=plan,
                    test_cmd="pytest",
                    allow_mixed_revisions=True,
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda r, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["mixed_code_revisions"] is True
    assert any(j["job"] == "mlr-reinstall-editable" for j in op.launched_jobs)
    manifest_meta = json.loads(op.uploaded_files["/content/mlr/manifest_meta.json"])
    validate_against_schema(manifest_meta, "manifest.schema.json")
    assert manifest_meta["commit"]["mixed_code_revisions"] is True


def test_patch_rejects_failing_evidence_dirty_tree_and_invalid_cli_flags(tmp_path: Path) -> None:
    plan = _plan()
    run_key = _run_key()
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task=plan.task,
        commit_sha=SHA0,
        commit_short=SHA0[:12],
        branch="exp/stepb-20261213",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["A100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["sync", "train"],
    )
    st.transition(RunState.PREFLIGHT)
    st.transition(RunState.ACQUIRING)
    st.transition(RunState.PROVISIONING)
    st.transition(RunState.RUNNING)
    st.data["hold"] = {"active": True, "trigger": "step_failed", "step_id": "train", "holds_used": 1}
    st.transition(RunState.HOLDING)
    bridge = RichFakeBridge(existing_files=dict(DRIVE))

    # Dirty tree rejected
    with pytest.raises(RunnerError) as e_dirty:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=tmp_path,
            git=MutableMockGit(sha=SHA1, dirty=True, changed_files=["train/train_precip.py"], diff_text=_clean_diff()),
            bridge=bridge,
            plan=plan,
            test_cmd="pytest",
            local_runner=_ok_evidence_runner,
        )
    assert e_dirty.value.error_class == ErrorClass.GUARDRAIL

    # Failing test evidence rejected and no PATCH_REQUEST written
    with pytest.raises(RunnerError) as e_fail:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=tmp_path,
            git=MutableMockGit(sha=SHA1, changed_files=["train/train_precip.py"], diff_text=_clean_diff()),
            bridge=bridge,
            plan=plan,
            test_cmd="pytest",
            local_runner=lambda cmd, **kw: (1, "AssertionError: test failed\n", False),
        )
    assert e_fail.value.error_class == ErrorClass.GUARDRAIL
    assert not (sp.parent / PATCH_REQUEST_FILENAME).exists()

    # CLI validation: run --hold-timeout-min > 15 rejected with ExitCode.USAGE
    plan_file = tmp_path / "p.toml"
    plan_file.write_text(
        'task = "t"\ngpu_priority = ["A100"]\ncu_budget = 10\nmax_gpu_hours = 1\n'
        '[[steps]]\nid = "s1"\nkind = "train"\nio = "overlap"\ncmd = "echo ok"\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    r_bad = runner.invoke(app, ["run", str(plan_file), "--on-step-fail", "hold", "--hold-timeout-min", "20", "--json"])
    assert r_bad.exit_code == int(ExitCode.USAGE)
    assert json.loads(r_bad.output.strip())["ok"] is False

    # CLI release on non-HOLDING run fails with GUARDRAIL
    st.transition(RunState.TEARDOWN)
    st.transition(RunState.FAILED)
    r_rel = runner.invoke(app, ["release", run_key, "--state-dir", str(tmp_path), "--json"])
    assert r_rel.exit_code == int(ExitCode.GUARDRAIL)
    assert json.loads(r_rel.output.strip())["ok"] is False


# ---------------------------------------------------------------- 7. #461 + #462 Audit Regression Suite


def test_p0_1_hot_patch_then_preemption_preserves_run_id_and_reuploads_diff(tmp_path: Path) -> None:
    """#461 P0 #1: After hot-patch + subsequent preemption, attempt 2 keeps initial run_id and re-uploads hot_patch_1.diff."""
    plan = _plan(
        steps=[
            {"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "resumable": True, "max_retries": 0},
        ]
    )
    run_key = _run_key()
    bridge = RichFakeBridge(existing_files={**DRIVE, f"ckpt/{run_key}": "ckpt"})
    op = HoldFakeOperator(
        gpu_sequence=["A100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # attempt 1 fails -> HOLDING -> patched to SHA1
            RunnerError(ErrorClass.NOT_FOUND, "Session lost (404)", exit_code=ExitCode.NOT_FOUND),  # preempted on rev1!
            {"state": "exited", "exit_code": 0},  # attempt 2 on new VM succeeds -> DONE
        ],
        session_alive_seq=[True, True, False],  # alive across 2 HOLDING polls -> patch applied -> dead when 404 hits on rev1!
    )
    git_run = MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path)
    submitted = [False]
    t = [0.0]

    def sleep(s: float) -> None:
        t[0] += max(s, 5.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not submitted[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                submitted[0] = True
                prepare_and_submit_patch(
                    run_key=run_key,
                    state_root=tmp_path,
                    git=MutableMockGit(
                        sha=SHA1,
                        branch=git_run.branch,
                        changed_files=["train/train_precip.py"],
                        diff_text=_clean_diff(),
                        tar_sha=TAR1_SHA,
                        repo_dir=tmp_path,
                    ),
                    bridge=bridge,
                    plan=plan,
                    test_cmd="pytest",
                    local_runner=_ok_evidence_runner,
                    wait_timeout_s=0.0,
                )

    diff_uploads: list[tuple[str, str]] = []
    orig_upload = op.upload_text_file

    def _track_upload(session: str, remote_path: str, content: str, **kw: Any) -> dict[str, Any]:
        if remote_path.endswith("hot_patch_1.diff"):
            diff_uploads.append((session, remote_path))
        return orig_upload(session, remote_path, content, **kw)

    op.upload_text_file = _track_upload  # type: ignore[method-assign]

    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=git_run,  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=lambda: t[0],
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda r, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    # run_id MUST stay locked to SHA0[:12] across attempt 1 and attempt 2!
    assert res["run_id"] == run_key
    assert len(op.acquire_calls) == 2
    # hot_patch_1.diff uploaded onto BOTH attempt 1 (during patch) and attempt 2 (during re-provisioning)!
    assert ("mlr-stepb-exp-a1", f"/content/mlr/out/{run_key}/scripts/hot_patch_1.diff") in diff_uploads
    assert ("mlr-stepb-exp-a2", f"/content/mlr/out/{run_key}/scripts/hot_patch_1.diff") in diff_uploads
    manifest_meta = json.loads(op.uploaded_files["/content/mlr/manifest_meta.json"])
    assert manifest_meta["run_id"] == run_key
    assert manifest_meta["commit"]["initial_sha"] == SHA0
    assert manifest_meta["commit"]["sha"] == SHA1


def test_p0_2_session_rotate_during_hold_rotates_instead_of_aborting(tmp_path: Path) -> None:
    """#461 P0 #2: _check_budget_and_wall returning 'session_rotate' during HOLDING triggers rotate, NOT ABORTED."""
    plan = _plan(
        max_gpu_hours=30.0,
        session_max_hours=23.3,
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}],
    )
    run_key = _run_key()
    t = [0.0]

    def clock() -> float:
        return t[0]

    jumped = [False]

    def sleep(s: float) -> None:
        t[0] += max(s, 1.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not jumped[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                jumped[0] = True
                # Advance past 23.3h session rotation threshold during HOLDING
                t[0] += 23.4 * 3600.0

    op = HoldFakeOperator(
        gpu_sequence=["A100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 1, "log_tail": CKPT_TB},  # attempt 1 fails -> HOLDING -> session_rotate
            {"state": "exited", "exit_code": 0},  # rotated attempt 2 succeeds
        ],
    )
    # Keep wall clock aligned with monotonic inside hold (do not trigger 10m hold timeout before session_rotate)
    fixed_wall = datetime(2026, 12, 13, 10, 0, 0, tzinfo=timezone.utc)
    # Note: dt_mono would also jump +23.4h if clock jumped inside hold! Instead start attempt 23.25h ago
    # by setting session_max_hours=0.25 and having attempt run 0.24h before failing, then 0.02h in hold.
    plan2 = _plan(
        max_gpu_hours=30.0,
        session_max_hours=0.25,  # 15 min
        hold_timeout_min=5.0,
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}],
    )
    t2 = [0.0]
    in_hold_seen = [False]

    def sleep2(s: float) -> None:
        t2[0] += max(s, 5.0)
        sp = tmp_path / "runs" / run_key / "run_state.json"
        if sp.is_file() and not in_hold_seen[0]:
            if StateStore.load(sp).state == RunState.HOLDING:
                in_hold_seen[0] = True
                t2[0] += 180.0  # 3 min (< 5 min hold timeout), pushes attempt elapsed > 15 min session_max_hours!

    # Advance attempt clock to 13 min during first step poll so 13 + 3 = 16 min > 15 min session_max_hours
    # Wait: hold eligibility requires attempt_elapsed_h + hold_h < session_max_hours!
    # So use session_max_hours=0.35 (21m), hold_timeout_min=5m, enter hold at 15m (15+5=20 < 21 -> eligible!),
    # then advance 7m? Wait: 7m > 5m hold timeout. Instead patch executor._check_budget_and_wall once in HOLDING
    # to return "session_rotate" (directly testing the exact P0 #2 string-matching contract!).
    plan3 = _plan(
        max_gpu_hours=30.0,
        session_max_hours=23.3,
        hold_timeout_min=10.0,
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}],
    )
    from colab_ml_runner.steps import StepExecutor

    orig_cbw = StepExecutor._check_budget_and_wall
    returned_rotate = [False]

    def _fake_cbw(self_exec: StepExecutor, **kw: Any) -> str:
        if self_exec.state.state == RunState.HOLDING and not returned_rotate[0]:
            returned_rotate[0] = True
            return "session_rotate"
        return orig_cbw(self_exec, **kw)

    monkey = pytest.MonkeyPatch()
    monkey.setattr(StepExecutor, "_check_budget_and_wall", _fake_cbw)
    try:
        clock3, sleep3 = _make_clock()
        orch = RunOrchestrator(
            operator=op,  # type: ignore[arg-type]
            bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
            git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
            state_root=tmp_path,
            poll_interval_s=0.0,
            settle_poll_s=0.0,
            hold_poll_interval_s=0.0,
            sleep_fn=sleep3,
            clock_fn=clock3,
            wall_now_fn=lambda: fixed_wall,
            local_smoke_runner=_ok_evidence_runner,
            listener_check=lambda r, rk: True,
        )
        res = orch.run(plan3)
    finally:
        monkey.undo()

    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert st.data["hold"]["resolution"] == "rotate"
    assert st.data["attempts"][0]["end_reason"] == "session_rotate"
    assert len(op.acquire_calls) == 2


def test_o2_reconcile_ignores_stale_rev0_drive_marker_after_from_step_reset(tmp_path: Path) -> None:
    """#462 O2: Drive still has rev0 'done' marker for a step reset by --from-step; reconcile MUST keep it pending."""
    plan = _plan()
    run_key = _run_key()
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task=plan.task,
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/stepb",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["A100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["sync", "train"],
    )
    st.data["commit"]["initial_sha"] = SHA0
    st.data["current"] = {"attempt": 1, "session": "mlr-stepb-exp-a1", "gpu": "A100", "run_id": run_key}
    st.data["code_revisions"] = [
        {"rev": 0, "sha": SHA0},
        {"rev": 1, "sha": SHA1, "patched_before_step": "sync"},
    ]
    st.save()

    # Drive STILL has stale rev0 done marker for `sync`, and fresh rev1 done marker for `train`
    bridge = RichFakeBridge(
        existing_files={
            f"outputs/{run_key}/steps/sync.json": json.dumps({"status": "done", "code_sha": SHA0, "gpu": "A100"}),
            f"outputs/{run_key}/steps/train.json": json.dumps({"status": "done", "code_sha": SHA1, "gpu": "A100"}),
        }
    )
    orch = RunOrchestrator(
        operator=HoldFakeOperator(),  # type: ignore[arg-type]
        bridge=bridge,  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
    )
    orch._reconcile_steps_from_drive(plan, st)
    assert st.data["steps"]["sync"]["status"] == "pending"  # Stale rev0 marker ignored!
    assert st.data["steps"]["train"]["status"] == "done"  # Fresh rev1 marker accepted!


def test_o3b_drive_ckpt_restore_filters_invalidated_rev0_ckpts_and_keeps_preserved_best(tmp_path: Path) -> None:
    """#462 O3(b): _plan_ckpt_restore excludes rev0 checkpoints invalidated by hot-patch while keeping preserved *_best* and rev1 ckpts."""
    run_key = _run_key()
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task="stepb-exp",
        commit_sha=SHA1,
        commit_short=SHA1[:12],
        branch="exp/stepb",
        dirty=False,
        patch_sha256=None,
        plan_sha256="f" * 64,
        gpu_priority=["A100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["pretrain", "train"],
    )
    st.data["invalidated_ckpts"] = [
        {
            "rev": 1,
            "invalidated_at": "2026-12-13T10:00:00Z",
            "reset_step_ids": ["train"],
            "reset_globs": ["*train*"],
            "preserved_globs": ["*pretrain*"],
            "wipe_all": False,
        }
    ]
    st.save()

    class LsBridge(RichFakeBridge):
        def drive_ls(self, remote_drive_rel: str, *, recursive: bool = True) -> dict[str, Any]:
            return {
                "entries": [
                    {"Path": "pretrain_best.pt", "Size": 100, "IsDir": False, "ModTime": "2026-12-13T09:30:00Z"},
                    {"Path": "train_step50.pt", "Size": 200, "IsDir": False, "ModTime": "2026-12-13T09:50:00Z"},
                    {"Path": "last.pt", "Size": 150, "IsDir": False, "ModTime": "2026-12-13T09:55:00Z"},
                    {"Path": "train_step10_rev1.pt", "Size": 220, "IsDir": False, "ModTime": "2026-12-13T10:15:00Z"},
                ]
            }

    orch = RunOrchestrator(
        operator=HoldFakeOperator(),  # type: ignore[arg-type]
        bridge=LsBridge(existing_files={f"ckpt/{run_key}": "dir"}),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA1, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
    )
    should, selected, _bytes = orch._plan_ckpt_restore(st)
    assert should is True
    assert "pretrain_best.pt" in selected
    assert "train_step10_rev1.pt" in selected
    assert "train_step50.pt" not in selected
    assert "last.pt" not in selected


def test_p1_4_and_o7_ancestor_check_and_toctou_head_change_rejected(tmp_path: Path) -> None:
    """#461 #4 (non-descendant rollback/rebase) and #462 O7 (HEAD moved during local tests) both rejected cleanly."""
    plan = _plan()
    run_key = _run_key()
    sp = tmp_path / "runs" / run_key / "run_state.json"
    st = StateStore.create_initial(
        state_path=sp,
        run_key=run_key,
        task=plan.task,
        commit_sha=SHA0,
        commit_short=SHA0[:12],
        branch="exp/stepb-20261213",
        dirty=False,
        patch_sha256=None,
        plan_sha256=plan.plan_sha256,
        gpu_priority=["A100"],
        cu_budget=60.0,
        max_gpu_hours=6.0,
        step_ids=["sync", "train"],
    )
    st.transition(RunState.PREFLIGHT)
    st.transition(RunState.ACQUIRING)
    st.transition(RunState.PROVISIONING)
    st.transition(RunState.RUNNING)
    st.data["hold"] = {"active": True, "trigger": "step_failed", "step_id": "train", "holds_used": 1}
    st.transition(RunState.HOLDING)
    bridge = RichFakeBridge(existing_files=dict(DRIVE))

    # Non-ancestor (e.g. git reset --hard HEAD~1 or rebase) -> rejected!
    with pytest.raises(RunnerError) as e_anc:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=tmp_path,
            git=MutableMockGit(
                sha=SHA1,
                ancestor_ok=False,
                changed_files=["train/train_precip.py"],
                diff_text=_clean_diff(),
            ),
            bridge=bridge,
            plan=plan,
            test_cmd="pytest",
            local_runner=_ok_evidence_runner,
            wait_timeout_s=0.0,
        )
    assert e_anc.value.details["gate"] == "ancestor_check"

    # TOCTOU: HEAD moves to a third commit while tests are running -> rejected BEFORE create_archive!
    toctou_git = MutableMockGit(
        sha=SHA1,
        changed_files=["train/train_precip.py"],
        diff_text=_clean_diff(),
        repo_dir=tmp_path,
    )
    archived = [False]
    orig_arch = toctou_git.create_archive

    def _fail_if_archived(dest: Path) -> str:
        archived[0] = True
        return orig_arch(dest)

    toctou_git.create_archive = _fail_if_archived  # type: ignore[method-assign]

    def _mutate_head_during_test(cmd: str, **kw: Any) -> tuple[int, str, bool]:
        toctou_git.sha = "9" * 40
        return 0, "ok\n", False

    with pytest.raises(RunnerError) as e_toc:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=tmp_path,
            git=toctou_git,
            bridge=bridge,
            plan=plan,
            test_cmd="pytest",
            local_runner=_mutate_head_during_test,
            wait_timeout_s=0.0,
        )
    assert e_toc.value.details["gate"] == "toctou_head_changed"
    assert archived[0] is False


def test_p1_5a_hardware_fault_swaps_vm_without_in_place_retry_or_hold(tmp_path: Path) -> None:
    """#461 5a + #462 hardware class: GPU ECC/Xid swaps to a fresh VM (no in-place retry, no hold, no GPU exclusion)."""
    assert classify_failure_kind(1, "Xid 79: GPU has fallen off the bus")[0] == "hardware"
    assert classify_failure_kind(1, "CUDA error: uncorrectable ECC error encountered")[0] == "hardware"

    plan = _plan(
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 3}],
    )
    run_key = _run_key()
    op = HoldFakeOperator(
        gpu_sequence=["A100", "A100"],
        progress_script=[
            {"state": "exited", "exit_code": 1, "log_tail": "RuntimeError: CUDA error: uncorrectable ECC error"},
            {"state": "exited", "exit_code": 0},  # succeeds on fresh A100 VM!
        ],
    )
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        hold_poll_interval_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
        local_smoke_runner=_ok_evidence_runner,
        listener_check=lambda r, rk: True,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    st = StateStore.load(tmp_path / "runs" / run_key / "run_state.json")
    assert "HOLDING" not in [h["state"] for h in st.data["state_history"]]
    assert st.data["excluded_gpus"] == []  # GPU type NOT excluded!
    assert st.data["attempts"][0]["end_reason"] == "hardware_fault"
    assert len(op.acquire_calls) == 2
    assert len([j for j in op.launched_jobs if str(j["job"]).startswith("train-a")]) == 2  # 1 on bad VM + 1 on good VM


def test_p1_5b_vm_smoke_only_exposes_pulled_inputs_and_json_and_code_rev(tmp_path: Path) -> None:
    """#461 5b: VM smoke env includes ONLY pulled vm_inputs + MLR_INPUTS_JSON + MLR_CODE_SHA + MLR_CODE_REV."""
    plan = _plan(
        on_step_fail="teardown",
        smoke={"vm_cmd": "python vm_smoke.py", "vm_inputs": ["ckpts"]},
        steps=[{"id": "train", "kind": "train", "io": "overlap", "cmd": "python t.py", "max_retries": 0}],
    )
    op = HoldFakeOperator(gpu_sequence=["A100"], smoke_rc_seq=[0], progress_script=[{"state": "exited", "exit_code": 0}])
    clock, sleep = _make_clock()
    orch = RunOrchestrator(
        operator=op,  # type: ignore[arg-type]
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),  # type: ignore[arg-type]
        git=MutableMockGit(sha=SHA0, tar_sha=TAR0_SHA, repo_dir=tmp_path),  # type: ignore[arg-type]
        state_root=tmp_path,
        poll_interval_s=0.0,
        settle_poll_s=0.0,
        sleep_fn=sleep,
        clock_fn=clock,
    )
    res = orch.run(plan)
    assert res["state"] == "DONE"
    smoke_job = next(j for j in op.launched_jobs if j["job"] == "mlr-smoke")
    env = smoke_job["env"]
    assert env["MLR_INPUT_ckpts"] == "/content/mlr/inputs/ckpts"
    assert "MLR_INPUT_big" not in env
    assert json.loads(env["MLR_INPUTS_JSON"]) == {"ckpts": "/content/mlr/inputs/ckpts"}
    assert env["MLR_CODE_SHA"] == SHA0
    assert env["MLR_CODE_REV"] == "0"


def test_o6_patch_wait_confirms_accepted_rejected_hold_ended_and_timeout(tmp_path: Path) -> None:
    """#462 O6: prepare_and_submit_patch(wait_timeout_s>0) reports accepted, rejected, hold_ended, and WAIT_TIMEOUT."""
    plan = _plan()
    run_key = _run_key()

    def _setup_hold(sub: str) -> tuple[Path, StateStore]:
        root = tmp_path / sub
        sp = root / "runs" / run_key / "run_state.json"
        st = StateStore.create_initial(
            state_path=sp,
            run_key=run_key,
            task=plan.task,
            commit_sha=SHA0,
            commit_short=SHA0[:12],
            branch="exp/stepb-20261213",
            dirty=False,
            patch_sha256=None,
            plan_sha256=plan.plan_sha256,
            gpu_priority=["A100"],
            cu_budget=60.0,
            max_gpu_hours=6.0,
            step_ids=["sync", "train"],
        )
        st.transition(RunState.PREFLIGHT)
        st.transition(RunState.ACQUIRING)
        st.transition(RunState.PROVISIONING)
        st.transition(RunState.RUNNING)
        st.data["hold"] = {
            "active": True,
            "applying": False,
            "trigger": "step_failed",
            "step_id": "train",
            "holds_used": 1,
            "patch_error": None,
            "patch_error_seq": 0,
            "resolution": None,
        }
        st.transition(RunState.HOLDING)
        return root, st

    # Case 1: Accepted
    r1, st1 = _setup_hold("acc")
    t1 = [0.0]

    def _sleep_acc(s: float) -> None:
        t1[0] += s
        st1.data["commit"]["sha"] = SHA1
        st1.data["hold"]["active"] = False
        st1.data["hold"]["resolution"] = "patched"
        st1.transition(RunState.RUNNING)

    res_acc = prepare_and_submit_patch(
        run_key=run_key,
        state_root=r1,
        git=MutableMockGit(sha=SHA1, changed_files=["train/train_precip.py"], diff_text=_clean_diff(), repo_dir=r1),
        bridge=RichFakeBridge(existing_files=dict(DRIVE)),
        plan=plan,
        test_cmd="pytest",
        local_runner=_ok_evidence_runner,
        wait_timeout_s=30.0,
        wait_poll_s=1.0,
        clock_fn=lambda: t1[0],
        sleep_fn=_sleep_acc,
    )
    assert res_acc["accepted"] is True and res_acc["outcome"] == "accepted"

    # Case 2: Rejected by runner (recoverable patch_error_seq incremented)
    r2, st2 = _setup_hold("rej")
    t2 = [0.0]

    def _sleep_rej(s: float) -> None:
        t2[0] += s
        st2.data["hold"]["patch_error"] = "from_sha mismatch"
        st2.data["hold"]["patch_error_seq"] = 1
        st2.save()

    with pytest.raises(RunnerError) as e_rej:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=r2,
            git=MutableMockGit(sha=SHA1, changed_files=["train/train_precip.py"], diff_text=_clean_diff(), repo_dir=r2),
            bridge=RichFakeBridge(existing_files=dict(DRIVE)),
            plan=plan,
            test_cmd="pytest",
            local_runner=_ok_evidence_runner,
            wait_timeout_s=30.0,
            wait_poll_s=1.0,
            clock_fn=lambda: t2[0],
            sleep_fn=_sleep_rej,
        )
    assert e_rej.value.details["outcome"] == "rejected"

    # Case 3: Hold expired before runner accepted
    r3, st3 = _setup_hold("exp")
    t3 = [0.0]

    def _sleep_exp(s: float) -> None:
        t3[0] += s
        st3.data["hold"]["active"] = False
        st3.data["hold"]["resolution"] = "timeout"
        st3.transition(RunState.TEARDOWN)

    with pytest.raises(RunnerError) as e_exp:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=r3,
            git=MutableMockGit(sha=SHA1, changed_files=["train/train_precip.py"], diff_text=_clean_diff(), repo_dir=r3),
            bridge=RichFakeBridge(existing_files=dict(DRIVE)),
            plan=plan,
            test_cmd="pytest",
            local_runner=_ok_evidence_runner,
            wait_timeout_s=30.0,
            wait_poll_s=1.0,
            clock_fn=lambda: t3[0],
            sleep_fn=_sleep_exp,
        )
    assert e_exp.value.details["outcome"] == "hold_ended"

    # Case 4: Wait timeout
    r4, _st4 = _setup_hold("to")
    t4 = [0.0]

    def _sleep_to(s: float) -> None:
        t4[0] += s

    with pytest.raises(RunnerError) as e_to:
        prepare_and_submit_patch(
            run_key=run_key,
            state_root=r4,
            git=MutableMockGit(sha=SHA1, changed_files=["train/train_precip.py"], diff_text=_clean_diff(), repo_dir=r4),
            bridge=RichFakeBridge(existing_files=dict(DRIVE)),
            plan=plan,
            test_cmd="pytest",
            local_runner=_ok_evidence_runner,
            wait_timeout_s=5.0,
            wait_poll_s=2.0,
            clock_fn=lambda: t4[0],
            sleep_fn=_sleep_to,
        )
    assert e_to.value.exit_code == ExitCode.WAIT_TIMEOUT


