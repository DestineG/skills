"""Integration tests for the fail-closed isolated runtime launcher (scripts/run.py)."""

from __future__ import annotations

import hashlib, importlib.util, json, os, shutil, subprocess, sys, venv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RUN_PY, ENTRY_PY = ROOT / "scripts" / "run.py", ROOT / "scripts" / "_entry.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _site_packages(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Lib" / "site-packages"
    return venv_dir / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"


@pytest.fixture(scope="module")
def base_venv(tmp_path_factory):
    vdir = tmp_path_factory.mktemp("isolated_venv") / "venv"
    venv.EnvBuilder(with_pip=False).create(vdir)
    sp = _site_packages(vdir)
    (sp / "_ms_relay_test_deps.pth").write_text(f"{_site_packages(Path(sys.prefix))}\n", encoding="utf-8")
    (sp / "_verified_probe.py").write_text("OK = True\n", encoding="utf-8")
    return vdir


def _build_hub_fixture(tmp_path: Path, base_venv: Path) -> dict[str, Path]:
    hub = tmp_path / "hub"
    rev = hub / "installed" / "ms-relay" / "revisions" / "rev1"
    skill = rev / "skill"
    (skill / "scripts").mkdir(parents=True)
    for src, dst in ((RUN_PY, skill / "scripts/run.py"), (ENTRY_PY, skill / "scripts/_entry.py"),
                     (ROOT / "skill-runtime.toml", skill / "skill-runtime.toml"),
                     (ROOT / "requirements.lock", skill / "requirements.lock")):
        shutil.copy2(src, dst)
    shutil.copytree(ROOT / "src", skill / "src", ignore=shutil.ignore_patterns("__pycache__"))
    rt, vdir = rev / ".runtime", rev / ".runtime/venv"
    shutil.copytree(base_venv, vdir, symlinks=(os.name != "nt"))
    py_rel = ".runtime/venv/Scripts/python.exe" if os.name == "nt" else ".runtime/venv/bin/python"
    py_path, probe = rev / py_rel, _site_packages(vdir) / "_verified_probe.py"
    receipt = {
        "schema_version": 1, "kind": "python-uv", "manifest_path": "skill-runtime.toml",
        "manifest_sha256": _sha256(skill / "skill-runtime.toml"), "lock_path": "requirements.lock",
        "lock_sha256": _sha256(skill / "requirements.lock"), "python_spec": ">=3.11",
        "verified_imports": ["modelscope", "modelscope_hub", "typer", "rich"],
        "venv_rel": ".runtime/venv", "python_rel": py_rel, "platform": sys.platform,
        "pyvenv_cfg_sha256": _sha256(vdir / "pyvenv.cfg"),
        "python_sha256": _sha256(py_path if os.name == "nt" else py_path.resolve(strict=True)),
        "verified_files": {probe.relative_to(rev).as_posix(): _sha256(probe)},
    }
    if os.name != "nt":
        receipt["python_realpath"] = str(py_path.resolve(strict=True))
    receipt_path = rt / "receipt.json"
    receipt_path.write_bytes((json.dumps(receipt, indent=2) + "\n").encode("utf-8"))
    state_path = hub / "state.json"
    state_path.write_text(json.dumps({
        "schema_version": 1, "hub_home": str(hub),
        "units": {"ms-relay": {"hosts": {"agy": {
            "rev_id": "rev1", "install_dir": str(skill),
            "spec_snapshot": {"runtime_receipt_sha256": _sha256(receipt_path)},
        }}}},
    }, indent=2) + "\n", encoding="utf-8")
    return {"hub": hub, "rev": rev, "skill": skill, "venv": vdir, "receipt": receipt_path, "state": state_path, "probe": probe}


def _invoke(script: Path, *args: str, cwd: Path, env: dict[str, str] | None = None):
    return subprocess.run(
        [sys.executable, "-I", "-B", str(script), *args], cwd=cwd, env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30, check=False,
    )


def test_missing_runtime_fails_closed(tmp_path):
    for rel, args in (("checkout", ("--help",)), ("hub/installed/ms-relay/revisions/rev1/skill", ("doctor", "--json"))):
        skill = tmp_path / rel
        (skill / "scripts").mkdir(parents=True)
        shutil.copy2(RUN_PY, skill / "scripts/run.py")
        shutil.copy2(ENTRY_PY, skill / "scripts/_entry.py")
        proc = _invoke(skill / "scripts/run.py", *args, cwd=tmp_path)
        assert proc.returncode == 8 and "GUARDRAIL" in proc.stderr
        if "--json" in args:
            payload = json.loads(proc.stdout)
            assert payload["ok"] is False and payload["cmd"] == "doctor" and payload["error"]["class"] == "GUARDRAIL"


@pytest.mark.parametrize("tamper", ["receipt", "verified_file", "pyvenv_cfg", "missing_state"])
def test_receipt_and_runtime_tamper_exit_8(tmp_path, base_venv, tamper):
    fx = _build_hub_fixture(tmp_path, base_venv)
    if tamper == "receipt":
        fx["receipt"].write_bytes(fx["receipt"].read_bytes() + b" ")
    elif tamper == "verified_file":
        fx["probe"].write_text("OK = False\n", encoding="utf-8")
    elif tamper == "pyvenv_cfg":
        cfg = fx["venv"] / "pyvenv.cfg"
        cfg.write_text(cfg.read_text(encoding="utf-8") + "\ninclude-system-site-packages = true\n", encoding="utf-8")
    elif tamper == "missing_state":
        fx["state"].unlink()
    proc = _invoke(fx["skill"] / "scripts/run.py", "--help", cwd=tmp_path)
    assert proc.returncode == 8 and "GUARDRAIL" in proc.stderr


def test_env_stripping_unit_and_subprocess(tmp_path, base_venv):
    spec = importlib.util.spec_from_file_location("ms_relay_launcher", RUN_PY)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    poisoned = {"PATH": os.environ.get("PATH", ""), "KEEP_ME": "yes", "PYTHONPATH": "/bad",
                "PYTHONHOME": "/bad", "PYTHONSTARTUP": "/bad.py", "PYTHONUSERBASE": "/bad", "VIRTUAL_ENV": "/bad"}
    cleaned = launcher.build_child_env(poisoned)
    assert cleaned["KEEP_ME"] == "yes" and cleaned["PYTHONDONTWRITEBYTECODE"] == "1"
    for var in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"):
        assert var not in cleaned

    fx = _build_hub_fixture(tmp_path, base_venv)
    (fx["skill"] / "scripts/_entry.py").write_text(
        "import json, os; print(json.dumps({k: os.environ.get(k) for k in "
        "('PYTHONPATH','PYTHONHOME','PYTHONSTARTUP','PYTHONUSERBASE','VIRTUAL_ENV','PYTHONDONTWRITEBYTECODE')}))\n",
        encoding="utf-8",
    )
    env = {**os.environ, "PYTHONPATH": str(tmp_path), "PYTHONSTARTUP": str(tmp_path / "x.py"),
           "PYTHONUSERBASE": str(tmp_path), "VIRTUAL_ENV": str(tmp_path)}
    proc = _invoke(fx["skill"] / "scripts/run.py", cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "PYTHONPATH": None, "PYTHONHOME": None, "PYTHONSTARTUP": None,
        "PYTHONUSERBASE": None, "VIRTUAL_ENV": None, "PYTHONDONTWRITEBYTECODE": "1",
    }


def test_happy_path_help_launch_from_neutral_cwd(tmp_path, base_venv):
    fx = _build_hub_fixture(tmp_path, base_venv)
    neutral = tmp_path / "neutral_cwd"
    neutral.mkdir()
    proc = _invoke(fx["skill"] / "scripts/run.py", "--help", cwd=neutral)
    assert proc.returncode == 0, proc.stderr
    for token in ("ms-relay", "doctor", "push", "pull", "replicate"):
        assert token in proc.stdout
    assert not list(fx["skill"].rglob("__pycache__"))
