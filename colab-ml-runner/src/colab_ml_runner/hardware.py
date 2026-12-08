"""GPU hardware capability catalog, A100 40G/80G detection, and numerics-lock filtering."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class GPUSpec:
    name: str  # Canonical Colab accelerator name: T4 | L4 | G4 | A100 | H100
    variant: str  # e.g. A100-40G, A100-80G, G4-96G, H100-80G
    sm: int  # Compute capability integer (e.g. 75, 80, 89, 90, 120)
    vram_gb: int
    bf16: bool
    fp8: bool
    fa3: bool  # FlashAttention-3 support
    rate_cu_per_hr: float
    rel_throughput: float  # Relative training throughput vs A100-40G = 1.0


# Empirical defaults aligned with references/gpu_catalog.md (A100 defaults to 40GB SXM4 unless nvidia_smi_name indicates 80GB).
GPU_CATALOG: dict[str, GPUSpec] = {
    "T4": GPUSpec(
        name="T4",
        variant="T4-16G",
        sm=75,
        vram_gb=16,
        bf16=False,
        fp8=False,
        fa3=False,
        rate_cu_per_hr=1.17,
        rel_throughput=0.08,
    ),
    "L4": GPUSpec(
        name="L4",
        variant="L4-24G",
        sm=89,
        vram_gb=24,
        bf16=True,
        fp8=False,
        fa3=False,
        rate_cu_per_hr=2.73,
        rel_throughput=0.22,
    ),
    "A100": GPUSpec(
        name="A100",
        variant="A100-40G",
        sm=80,
        vram_gb=40,
        bf16=True,
        fp8=False,
        fa3=False,
        rate_cu_per_hr=9.59,
        rel_throughput=1.00,
    ),
    "G4": GPUSpec(
        name="G4",
        variant="G4-96G",
        sm=120,
        vram_gb=96,
        bf16=True,
        fp8=True,
        fa3=False,
        rate_cu_per_hr=12.35,
        rel_throughput=1.77,
    ),
    "H100": GPUSpec(
        name="H100",
        variant="H100-80G",
        sm=90,
        vram_gb=80,
        bf16=True,
        fp8=True,
        fa3=True,
        rate_cu_per_hr=16.50,
        rel_throughput=2.10,
    ),
}

A100_80G_SPEC = GPUSpec(
    name="A100",
    variant="A100-80G",
    sm=80,
    vram_gb=80,
    bf16=True,
    fp8=False,
    fa3=False,
    rate_cu_per_hr=12.00,
    rel_throughput=1.15,
)


def resolve_gpu_spec(gpu: str, nvidia_smi_name: str | None = None) -> GPUSpec:
    """Resolve canonical GPU spec, distinguishing A100-40GB vs A100-80GB from nvidia_smi_name."""
    key = gpu.strip().upper()
    if key == "A100" and nvidia_smi_name:
        smi = nvidia_smi_name.upper()
        if "80GB" in smi or "80G" in smi:
            return A100_80G_SPEC
    if key not in GPU_CATALOG:
        raise ValueError(f"Unknown GPU '{gpu}'; expected one of {sorted(GPU_CATALOG)}")
    return GPU_CATALOG[key]


def _lock_requires_fa3(numerics_lock: Mapping[str, Any] | None) -> bool:
    if not numerics_lock:
        return False
    attn = str(numerics_lock.get("attn_backend") or "").lower()
    if attn == "fa3":
        return True
    wp = str(numerics_lock.get("window_pattern") or "").upper()
    # Sliding-window patterns such as "SSSL" rely on FA3 in nanochat-style kernels; "L" works everywhere.
    if wp and "S" in wp:
        return True
    return False


def is_gpu_compatible(
    gpu: str,
    *,
    requires: Any | None = None,
    numerics_lock: Mapping[str, Any] | None = None,
    nvidia_smi_name: str | None = None,
    allow_numerics_change: str = "never",
) -> bool:
    """Check whether `gpu` satisfies hard `[requires]` constraints and active `numerics_lock`."""
    try:
        spec = resolve_gpu_spec(gpu, nvidia_smi_name=nvidia_smi_name)
    except ValueError:
        return False

    if requires is not None:
        if getattr(requires, "bf16", False) and not spec.bf16:
            return False
        if getattr(requires, "fp8", False) and not spec.fp8:
            return False
        if getattr(requires, "fa3", False) and not spec.fa3:
            return False
        min_vram = getattr(requires, "min_vram_gb", None)
        if min_vram is not None and spec.vram_gb < float(min_vram):
            return False
        min_sm = getattr(requires, "min_sm", None)
        if min_sm is not None and spec.sm < int(min_sm):
            return False

    if numerics_lock and allow_numerics_change != "warn":
        prec = str(numerics_lock.get("precision") or "").lower()
        if prec == "fp8" and not spec.fp8:
            return False
        if prec == "bf16" and not spec.bf16:
            return False
        if _lock_requires_fa3(numerics_lock) and not spec.fa3:
            return False

    return True


def filter_compatible_gpus(
    candidates: Sequence[str],
    *,
    requires: Any | None = None,
    numerics_lock: Mapping[str, Any] | None = None,
    excluded_gpus: set[str] | frozenset[str] | None = None,
    allow_numerics_change: str = "never",
) -> list[str]:
    """Filter candidate GPUs in order by `[requires]`, active `numerics_lock`, and runtime exclusions."""
    excluded = {g.strip().upper() for g in (excluded_gpus or set())}
    out: list[str] = []
    for raw in candidates:
        name = raw.strip().upper()
        if name in excluded or name in out:
            continue
        if is_gpu_compatible(
            name,
            requires=requires,
            numerics_lock=numerics_lock,
            allow_numerics_change=allow_numerics_change,
        ):
            out.append(name)
    return out


def numerics_tradeoff_notes(
    *,
    requires: Any | None = None,
    numerics_lock: Mapping[str, Any] | None = None,
) -> list[str]:
    """Generate human-readable tradeoff explanations for active hardware/numerics constraints."""
    notes: list[str] = []
    prec = str((numerics_lock or {}).get("precision") or "").lower()
    if prec == "fp8" or (requires is not None and getattr(requires, "fp8", False)):
        notes.append("Locking fp8 restricts candidates to {G4, H100} and excludes A100/L4/T4.")
    if prec == "bf16" or (requires is not None and getattr(requires, "bf16", False)):
        notes.append("Requiring bf16 excludes T4; compatible with {L4, A100, G4, H100}.")
    if _lock_requires_fa3(numerics_lock) or (requires is not None and getattr(requires, "fa3", False)):
        notes.append("Using FA3 / sliding-window pattern (e.g. SSSL) restricts candidates to {H100}.")
    if requires is not None and getattr(requires, "min_vram_gb", None) is not None:
        vram = float(getattr(requires, "min_vram_gb"))
        if vram > 24:
            notes.append(f"min_vram_gb={vram:g} excludes T4 (16G) and L4 (24G).")
        elif vram > 16:
            notes.append(f"min_vram_gb={vram:g} excludes T4 (16G).")
    return notes
