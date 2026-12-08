"""TOML plan loader, schema validator, and template generator."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from colab_ml_runner.errors import ErrorClass, ExitCode, RunnerError
from colab_ml_runner.guards import is_secret_key, validate_gpu_priority, validate_task_name, validate_vm_path

SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "schemas"


def load_schema(name: str) -> dict[str, Any]:
    path = SCHEMAS_DIR / name
    if not path.is_file():
        raise RunnerError(
            ErrorClass.UNKNOWN,
            f"Schema file not found: {path}",
            exit_code=ExitCode.UNKNOWN,
        )
    return json.loads(path.read_text(encoding="utf-8"))


def validate_against_schema(instance: dict[str, Any], schema_name: str) -> None:
    schema = load_schema(schema_name)
    try:
        jsonschema.validate(instance=instance, schema=schema)
    except jsonschema.ValidationError as exc:
        raise RunnerError(
            ErrorClass.USAGE,
            f"Schema validation failed ({schema_name}): {exc.message}",
            exit_code=ExitCode.USAGE,
            details={"schema": schema_name, "path": list(exc.absolute_path)},
        ) from exc


@dataclass(frozen=True)
class InputSpec:
    alias: str
    kind: str  # model | dataset | artifact
    id: str
    revision: str = "main"
    drive_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "alias": self.alias,
            "kind": self.kind,
            "id": self.id,
            "revision": self.revision,
        }
        if self.drive_path is not None:
            d["drive_path"] = self.drive_path
        return d


@dataclass(frozen=True)
class RequiresSpec:
    bf16: bool = False
    fp8: bool = False
    fa3: bool = False
    min_vram_gb: float | None = None
    min_sm: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"bf16": self.bf16, "fp8": self.fp8, "fa3": self.fa3}
        if self.min_vram_gb is not None:
            d["min_vram_gb"] = self.min_vram_gb
        if self.min_sm is not None:
            d["min_sm"] = self.min_sm
        return d


@dataclass(frozen=True)
class GpuTierSpec:
    gpus: tuple[str, ...]
    from_min: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {"gpus": list(self.gpus), "from_min": self.from_min}


@dataclass(frozen=True)
class GpuProfileSpec:
    name: str
    tiers: tuple[GpuTierSpec, ...]
    max_wait_min: float = 240.0
    on_exhausted: str = "fail"  # ask | wait | fail

    def all_gpus(self) -> list[str]:
        seen: list[str] = []
        for tier in self.tiers:
            for g in tier.gpus:
                if g not in seen:
                    seen.append(g)
        return seen

    def unlock_map(self, allowed_gpus: list[str] | tuple[str, ...] | None = None) -> dict[str, float]:
        """Return `{gpu: from_min}` for GPUs whose earliest tier has `from_min > 0`."""
        allowed = set(allowed_gpus) if allowed_gpus is not None else None
        earliest: dict[str, float] = {}
        for tier in self.tiers:
            for g in tier.gpus:
                if allowed is not None and g not in allowed:
                    continue
                if g not in earliest or tier.from_min < earliest[g]:
                    earliest[g] = float(tier.from_min)
        return {g: m for g, m in earliest.items() if m > 0}

    def to_dict(self) -> dict[str, Any]:
        return {
            "tiers": [t.to_dict() for t in self.tiers],
            "max_wait_min": self.max_wait_min,
            "on_exhausted": self.on_exhausted,
        }


@dataclass(frozen=True)
class NumericsSpec:
    precision: str = "auto-pin"  # bf16 | fp8 | fp16 | fp32 | auto-pin
    window_pattern: str | None = None
    allow_change: str = "never"  # never | eval_only | warn

    def initial_lock(self) -> dict[str, Any] | None:
        lock: dict[str, Any] = {}
        if self.precision and self.precision != "auto-pin":
            lock["precision"] = self.precision
        if self.window_pattern:
            lock["window_pattern"] = self.window_pattern
        return lock or None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "precision": self.precision,
            "allow_change": self.allow_change,
        }
        if self.window_pattern is not None:
            d["window_pattern"] = self.window_pattern
        return d


@dataclass(frozen=True)
class StepSegment:
    profile_name: str
    steps: tuple["StepSpec", ...]
    switch_policy: str = "reuse-if-compatible"


@dataclass(frozen=True)
class StepSpec:
    id: str
    kind: str  # train | eval | bench_latency | bench_throughput | preprocess | custom
    io: str  # quiet | overlap
    cmd: str
    resumable: bool = False
    max_retries: int = 1
    timeout_min: float = 120.0
    prefetch: tuple[str, ...] = ()
    inputs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    env_from_local: tuple[str, ...] = ()
    rerun_on_new_vm: bool = False
    stop_grace_s: int | None = None
    gpu_profile: str | None = None
    switch_policy: str = "reuse-if-compatible"

    @property
    def is_benchmark(self) -> bool:
        return self.kind in {"bench_latency", "bench_throughput"}

    def effective_stop_grace_s(self, default_grace_s: int = 600) -> int:
        if self.stop_grace_s is not None:
            return int(self.stop_grace_s)
        if self.kind == "train":
            return max(600, int(default_grace_s))
        return min(120, int(default_grace_s))

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "io": self.io,
            "cmd": self.cmd,
            "resumable": self.resumable,
            "max_retries": self.max_retries,
            "timeout_min": self.timeout_min,
            "prefetch": list(self.prefetch),
            "inputs": list(self.inputs),
            "env": dict(self.env),
            "env_from_local": list(self.env_from_local),
            "rerun_on_new_vm": self.rerun_on_new_vm,
            "switch_policy": self.switch_policy,
        }
        if self.stop_grace_s is not None:
            d["stop_grace_s"] = self.stop_grace_s
        if self.gpu_profile is not None:
            d["gpu_profile"] = self.gpu_profile
        return d


@dataclass(frozen=True)
class ExperimentPlan:
    task: str
    gpu_priority: tuple[str, ...]
    cu_budget: float
    max_gpu_hours: float
    steps: tuple[StepSpec, ...]
    inputs: tuple[InputSpec, ...] = ()
    high_mem: bool = False
    max_rate: float | None = None
    env_snapshot: str | None = None
    requirements_file: str | None = None
    venv_path: str | None = None
    session_max_hours: float = 23.3
    ckpt_watch_mode: str = "mirror"
    ckpt_watch_bwlimit: str | None = "25M"
    requires: RequiresSpec | None = None
    gpu_profiles: dict[str, GpuProfileSpec] = field(default_factory=dict)
    numerics: NumericsSpec | None = None
    gpu_decision: dict[str, Any] | None = None
    plan_sha256: str = ""
    raw_toml: str = ""
    source_path: Path | None = None

    def default_profile(self) -> GpuProfileSpec:
        return GpuProfileSpec(
            name="default",
            tiers=(GpuTierSpec(gpus=self.gpu_priority, from_min=0.0),),
            max_wait_min=240.0,
            on_exhausted="fail",
        )

    def profile_for_name(self, name: str | None) -> GpuProfileSpec:
        if name and name in self.gpu_profiles:
            return self.gpu_profiles[name]
        if not name and len(self.gpu_profiles) == 1:
            return next(iter(self.gpu_profiles.values()))
        return self.default_profile()

    def profile_for_step(self, step: StepSpec) -> GpuProfileSpec:
        return self.profile_for_name(step.gpu_profile)

    def build_segments(self) -> list[StepSegment]:
        """Merge adjacent steps sharing the same effective gpu_profile into segments."""
        segments: list[StepSegment] = []
        for st in self.steps:
            pname = st.gpu_profile or (
                next(iter(self.gpu_profiles.keys())) if len(self.gpu_profiles) == 1 else "default"
            )
            if segments and segments[-1].profile_name == pname:
                prev = segments[-1]
                segments[-1] = StepSegment(
                    profile_name=pname,
                    steps=(*prev.steps, st),
                    switch_policy=prev.switch_policy,
                )
            else:
                segments.append(
                    StepSegment(
                        profile_name=pname,
                        steps=(st,),
                        switch_policy=st.switch_policy,
                    )
                )
        return segments

    def input_by_alias(self, alias: str) -> InputSpec:
        for inp in self.inputs:
            if inp.alias == alias:
                return inp
        raise RunnerError(
            ErrorClass.USAGE,
            f"Unknown input alias '{alias}' in plan '{self.task}'.",
            exit_code=ExitCode.USAGE,
        )

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "task": self.task,
            "gpu_priority": list(self.gpu_priority),
            "cu_budget": self.cu_budget,
            "max_gpu_hours": self.max_gpu_hours,
            "high_mem": self.high_mem,
            "venv_path": self.venv_path,
            "session_max_hours": self.session_max_hours,
            "ckpt_watch_mode": self.ckpt_watch_mode,
            "ckpt_watch_bwlimit": self.ckpt_watch_bwlimit,
            "inputs": [i.to_dict() for i in self.inputs],
            "steps": [s.to_dict() for s in self.steps],
        }
        if self.max_rate is not None:
            d["max_rate"] = self.max_rate
        if self.env_snapshot is not None:
            d["env_snapshot"] = self.env_snapshot
        if self.requirements_file is not None:
            d["requirements_file"] = self.requirements_file
        if self.requires is not None:
            d["requires"] = self.requires.to_dict()
        if self.gpu_profiles:
            d["gpu"] = {"profiles": {k: v.to_dict() for k, v in self.gpu_profiles.items()}}
        if self.numerics is not None:
            d["numerics"] = self.numerics.to_dict()
        if self.gpu_decision is not None:
            d["meta"] = {"gpu_decision": dict(self.gpu_decision)}
        return d


def load_plan(path: Path | str) -> ExperimentPlan:
    """Load and strictly validate a `plan.toml` file against `plan.schema.json`."""
    p = Path(path)
    if not p.is_file():
        raise RunnerError(
            ErrorClass.USAGE,
            f"Plan file not found: {p}",
            exit_code=ExitCode.USAGE,
        )
    raw_bytes = p.read_bytes()
    raw_text = raw_bytes.decode("utf-8")
    plan_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise RunnerError(
            ErrorClass.USAGE,
            f"Invalid TOML in {p}: {exc}",
            exit_code=ExitCode.USAGE,
        ) from exc

    return parse_plan_dict(data, plan_sha256=plan_sha256, raw_toml=raw_text, source_path=p)


def parse_plan_dict(
    data: dict[str, Any],
    *,
    plan_sha256: str = "",
    raw_toml: str = "",
    source_path: Path | None = None,
) -> ExperimentPlan:
    validate_against_schema(data, "plan.schema.json")

    task = validate_task_name(data["task"])

    # Parse optional [gpu.profiles.*]
    gpu_profiles: dict[str, GpuProfileSpec] = {}
    gpu_section = data.get("gpu") or {}
    for pname, pval in (gpu_section.get("profiles") or {}).items():
        tiers_list: list[GpuTierSpec] = []
        for t in pval["tiers"]:
            t_gpus = tuple(validate_gpu_priority(list(t["gpus"])))
            tiers_list.append(GpuTierSpec(gpus=t_gpus, from_min=float(t.get("from_min", 0.0))))
        gpu_profiles[str(pname)] = GpuProfileSpec(
            name=str(pname),
            tiers=tuple(tiers_list),
            max_wait_min=float(pval.get("max_wait_min", 240.0)),
            on_exhausted=str(pval.get("on_exhausted", "fail")),
        )

    if data.get("gpu_priority") is not None:
        gpu_priority = tuple(validate_gpu_priority(list(data["gpu_priority"])))
    elif gpu_profiles:
        derived: list[str] = []
        for prof in gpu_profiles.values():
            for g in prof.all_gpus():
                if g not in derived:
                    derived.append(g)
        gpu_priority = tuple(validate_gpu_priority(derived))
    else:
        raise RunnerError(
            ErrorClass.USAGE,
            "Plan must specify either `gpu_priority` or `[gpu.profiles.<name>]`.",
            exit_code=ExitCode.USAGE,
        )

    requires_spec: RequiresSpec | None = None
    if data.get("requires") is not None:
        req_raw = data["requires"]
        requires_spec = RequiresSpec(
            bf16=bool(req_raw.get("bf16", False)),
            fp8=bool(req_raw.get("fp8", False)),
            fa3=bool(req_raw.get("fa3", False)),
            min_vram_gb=float(req_raw["min_vram_gb"]) if req_raw.get("min_vram_gb") is not None else None,
            min_sm=int(req_raw["min_sm"]) if req_raw.get("min_sm") is not None else None,
        )

    numerics_spec: NumericsSpec | None = None
    if data.get("numerics") is not None:
        num_raw = data["numerics"]
        numerics_spec = NumericsSpec(
            precision=str(num_raw.get("precision", "auto-pin")),
            window_pattern=num_raw.get("window_pattern"),
            allow_change=str(num_raw.get("allow_change", "never")),
        )

    meta_raw = data.get("meta") or {}
    gpu_decision = dict(meta_raw["gpu_decision"]) if isinstance(meta_raw.get("gpu_decision"), dict) else None

    venv_path_raw = data.get("venv_path")
    venv_path: str | None = str(venv_path_raw) if venv_path_raw is not None else None
    if venv_path is not None:
        validate_vm_path(venv_path, label="venv_path")

    inputs_raw = data.get("inputs", [])
    seen_aliases: set[str] = set()
    inputs: list[InputSpec] = []
    for item in inputs_raw:
        alias = item["alias"]
        if alias in seen_aliases:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Duplicate input alias '{alias}' in plan.",
                exit_code=ExitCode.USAGE,
            )
        seen_aliases.add(alias)
        inputs.append(
            InputSpec(
                alias=alias,
                kind=item["kind"],
                id=item["id"],
                revision=item.get("revision", "main"),
                drive_path=item.get("drive_path"),
            )
        )

    steps_raw = data["steps"]
    seen_step_ids: set[str] = set()
    steps: list[StepSpec] = []
    for item in steps_raw:
        sid = item["id"]
        if sid in seen_step_ids:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Duplicate step id '{sid}' in plan.",
                exit_code=ExitCode.USAGE,
            )
        seen_step_ids.add(sid)

        prefetch = tuple(item.get("prefetch", ()))
        step_inputs = tuple(item.get("inputs", ()))
        for alias in (*prefetch, *step_inputs):
            if alias not in seen_aliases:
                raise RunnerError(
                    ErrorClass.USAGE,
                    f"Step '{sid}' references unknown input alias '{alias}'.",
                    exit_code=ExitCode.USAGE,
                )

        step_env = dict(item.get("env", {}))
        for k in step_env:
            if is_secret_key(k):
                raise RunnerError(
                    ErrorClass.GUARDRAIL,
                    f"Step '{sid}' env key '{k}' looks like a secret and must not be stored in plan.toml. "
                    f"Use `env_from_local = [{k!r}]` and set '{k}' in your local environment instead.",
                    exit_code=ExitCode.GUARDRAIL,
                    details={"step": sid, "env_key": k},
                )
        env_from_local = tuple(item.get("env_from_local", ()))

        step_gpu_profile = item.get("gpu_profile")
        if step_gpu_profile is not None and step_gpu_profile not in gpu_profiles:
            raise RunnerError(
                ErrorClass.USAGE,
                f"Step '{sid}' references unknown gpu_profile '{step_gpu_profile}'.",
                exit_code=ExitCode.USAGE,
            )

        steps.append(
            StepSpec(
                id=sid,
                kind=item["kind"],
                io=item["io"],
                cmd=item["cmd"],
                resumable=bool(item.get("resumable", False)),
                max_retries=int(item.get("max_retries", 1)),
                timeout_min=float(item.get("timeout_min", 120.0)),
                prefetch=prefetch,
                inputs=step_inputs,
                env=step_env,
                env_from_local=env_from_local,
                rerun_on_new_vm=bool(item.get("rerun_on_new_vm", False)),
                stop_grace_s=int(item["stop_grace_s"]) if item.get("stop_grace_s") is not None else None,
                gpu_profile=step_gpu_profile,
                switch_policy=str(item.get("switch_policy", "reuse-if-compatible")),
            )
        )

    if not plan_sha256:
        plan_sha256 = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    return ExperimentPlan(
        task=task,
        gpu_priority=gpu_priority,
        cu_budget=float(data["cu_budget"]),
        max_gpu_hours=float(data["max_gpu_hours"]),
        steps=tuple(steps),
        inputs=tuple(inputs),
        high_mem=bool(data.get("high_mem", False)),
        max_rate=float(data["max_rate"]) if data.get("max_rate") is not None else None,
        env_snapshot=data.get("env_snapshot"),
        requirements_file=data.get("requirements_file"),
        venv_path=venv_path,
        session_max_hours=float(data.get("session_max_hours", 23.3)),
        ckpt_watch_mode=str(data.get("ckpt_watch_mode", "mirror")),
        ckpt_watch_bwlimit=data.get("ckpt_watch_bwlimit", "25M"),
        requires=requires_spec,
        gpu_profiles=gpu_profiles,
        numerics=numerics_spec,
        gpu_decision=gpu_decision,
        plan_sha256=plan_sha256,
        raw_toml=raw_toml,
        source_path=source_path,
    )


def render_default_plan_toml(task: str) -> str:
    validate_task_name(task)
    return (
        f'task = "{task}"\n'
        'gpu_priority = ["H100", "G4", "A100"]\n'
        "cu_budget = 60\n"
        "max_gpu_hours = 6\n"
        '# env_snapshot = "py312-torch"\n'
        '# requirements_file = "requirements.lock"\n'
        "\n"
        "[[inputs]]\n"
        'alias = "model"\n'
        'kind = "model"\n'
        'id = "Qwen/Qwen2.5-0.5B"\n'
        'revision = "main"\n'
        "\n"
        "[[steps]]\n"
        'id = "train"\n'
        'kind = "train"\n'
        'io = "overlap"\n'
        "resumable = true\n"
        "max_retries = 2\n"
        "timeout_min = 240\n"
        'cmd = "python train.py --model $MLR_INPUT_model --out $MLR_OUT --ckpt $MLR_CKPT_DIR"\n'
        "\n"
        "[[steps]]\n"
        'id = "bench-latency"\n'
        'kind = "bench_latency"\n'
        'io = "quiet"\n'
        "resumable = false\n"
        "max_retries = 1\n"
        "timeout_min = 60\n"
        'cmd = "python bench.py --model $MLR_INPUT_model --out $MLR_OUT/results/latency.json"\n'
    )
