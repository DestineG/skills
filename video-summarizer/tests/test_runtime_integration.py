from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import venv
import wave

import pytest

SKILL_ROOT = Path(__file__).resolve().parents[1]
RUN_PY = SKILL_ROOT / "scripts" / "run.py"
EXPECTED_VERIFY_IMPORTS = [
    "httpx",
    "socksio",
    "socks",
    "imageio_ffmpeg",
    "yt_dlp",
    "youtube_transcript_api",
]
_PROVISION_STRIP_PREFIXES = ("UV_", "PIP_", "PYTHON")
_PROVISION_STRIP_EXACT = frozenset(
    {
        "VIRTUAL_ENV",
        "XDG_CACHE_HOME",
        "CONDA_PREFIX",
        "POETRY_ACTIVE",
    }
)


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _python_rel() -> str:
    if os.name == "nt":
        return ".runtime/venv/Scripts/python.exe"
    return ".runtime/venv/bin/python"


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _canonical_receipt_digest(data: dict[str, object]) -> str:
    payload = {k: v for k, v in data.items() if k != "receipt_sha256"}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(canonical)


def _create_stub_venv(venv_dir: Path) -> Path:
    venv.create(venv_dir, with_pip=False)
    py = _venv_python(venv_dir)
    assert py.is_file()
    return py


def _copy_runtime_inputs(skill_dir: Path) -> None:
    shutil.copy2(SKILL_ROOT / "skill-runtime.toml", skill_dir / "skill-runtime.toml")
    shutil.copy2(SKILL_ROOT / "requirements.lock", skill_dir / "requirements.lock")


def _seed_stub_verified_file(rev_dir: Path, venv_dir: Path) -> dict[str, str]:
    stub_mod = venv_dir / "_stub_verified.py"
    if not stub_mod.exists():
        stub_mod.write_text("STUB = True\n", encoding="utf-8")
    return {stub_mod.relative_to(rev_dir).as_posix(): _sha256_file(stub_mod)}


def _probe_verified_files(venv_py: Path, rev_dir: Path, verify_imports: list[str]) -> dict[str, str]:
    probe_code = (
        "import contextlib, importlib, json, sys\n"
        "origins = []\n"
        "with contextlib.redirect_stdout(sys.stderr):\n"
        f"    for name in {verify_imports!r}:\n"
        "        mod = importlib.import_module(name)\n"
        "        origins.append(mod.__spec__.origin or getattr(mod, '__file__', None))\n"
        "print(json.dumps(origins))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [str(venv_py), "-I", "-B", "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    origins = json.loads(proc.stdout)
    files: dict[str, str] = {}
    for origin in origins:
        if origin == "built-in":
            continue
        target = Path(origin)
        assert target.is_file()
        files[target.relative_to(rev_dir).as_posix()] = _sha256_file(target)
    return dict(sorted(files.items()))


def _write_hub_state_ledger(
    hub_home: Path,
    unit_name: str,
    rev_id: str,
    skill_dir: Path,
    receipt_path: Path,
) -> Path:
    ledger = {
        "schema_version": 1,
        "hub_home": hub_home.as_posix(),
        "units": {
            unit_name: {
                "hosts": {
                    "codex": {
                        "rev_id": rev_id,
                        "install_dir": skill_dir.as_posix(),
                        "spec_snapshot": {
                            "runtime_receipt_sha256": _sha256_file(receipt_path),
                        },
                    }
                }
            }
        },
    }
    ledger_path = hub_home / "state.json"
    ledger_path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    return ledger_path


def _valid_receipt_payload(
    skill_dir: Path,
    venv_dir: Path,
    *,
    include_embedded_digest: bool = False,
    verified_files: dict[str, str] | None = None,
    omit_verified_files: bool = False,
) -> dict[str, object]:
    manifest_path = skill_dir / "skill-runtime.toml"
    lock_path = skill_dir / "requirements.lock"
    manifest = tomllib.loads(manifest_path.read_bytes().decode("utf-8"))
    cfg_path = venv_dir / "pyvenv.cfg"
    runtime_py = _venv_python(venv_dir)
    hash_target = runtime_py if os.name == "nt" else runtime_py.resolve(strict=True)

    payload: dict[str, object] = {
        "schema_version": 1,
        "kind": "python-uv",
        "manifest_path": "skill-runtime.toml",
        "manifest_sha256": _sha256_file(manifest_path),
        "lock_path": manifest["lock"],
        "lock_sha256": _sha256_file(lock_path),
        "python_spec": manifest["python"],
        "verified_imports": manifest.get("verify_imports", []),
        "venv_rel": ".runtime/venv",
        "python_rel": _python_rel(),
        "platform": sys.platform,
        "pyvenv_cfg_sha256": _sha256_file(cfg_path),
        "python_sha256": _sha256_file(hash_target),
        "python_version": "3.11.0",
        "machine": "test",
        "built_at": "2026-01-01T00:00:00+00:00",
    }
    if os.name != "nt":
        payload["python_realpath"] = str(hash_target)
    if not omit_verified_files:
        if verified_files is not None:
            payload["verified_files"] = verified_files
        elif (venv_dir / "_stub_verified.py").is_file():
            payload["verified_files"] = _seed_stub_verified_file(skill_dir.parent, venv_dir)
    if include_embedded_digest:
        payload["receipt_sha256"] = _canonical_receipt_digest(payload)
    return payload


def _write_receipt(
    runtime_dir: Path,
    skill_dir: Path | None = None,
    payload: object | None = None,
    *,
    include_embedded_digest: bool = False,
    verified_files: dict[str, str] | None = None,
    omit_verified_files: bool = False,
) -> Path:
    receipt_path = runtime_dir / "receipt.json"
    if payload is None:
        assert skill_dir is not None
        data: object = _valid_receipt_payload(
            skill_dir,
            runtime_dir / "venv",
            include_embedded_digest=include_embedded_digest,
            verified_files=verified_files,
            omit_verified_files=omit_verified_files,
        )
    else:
        data = payload
    receipt_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return receipt_path


def _create_dir_redirect(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target_dir), str(link_path))
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def _setup_hub_revision_stub(
    tmp_path: Path,
    name: str,
    *,
    fetch_code: str | None = None,
    with_venv: bool = True,
) -> tuple[Path, Path, Path]:
    rev_dir = tmp_path / "revisions" / name
    skill_dir = rev_dir / "skill"
    skill_scripts = skill_dir / "scripts"
    skill_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, skill_scripts / "run.py")
    _copy_runtime_inputs(skill_dir)
    (skill_scripts / "fetch.py").write_text(
        fetch_code
        if fetch_code is not None
        else "raise AssertionError('fetch.py must not execute on invalid runtime')\n",
        encoding="utf-8",
    )
    runtime_dir = rev_dir / ".runtime"
    runtime_dir.mkdir(parents=True)
    if with_venv:
        venv_dir = runtime_dir / "venv"
        _create_stub_venv(venv_dir)
        vf = _seed_stub_verified_file(rev_dir, venv_dir)
        _write_receipt(runtime_dir, skill_dir, verified_files=vf)
    return rev_dir, skill_scripts, runtime_dir


def _sanitized_provision_env(cache_dir: str) -> dict[str, str]:
    """Mirror skill_hub/runtime.py production provisioning env sanitization."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(_PROVISION_STRIP_PREFIXES)
        and k.upper() not in _PROVISION_STRIP_EXACT
    }
    env.update(
        UV_NO_PROJECT="1",
        UV_NO_CONFIG="1",
        UV_PYTHON_DOWNLOADS="never",
        UV_NO_CACHE="1",
        UV_CACHE_DIR=cache_dir,
        XDG_CACHE_HOME=cache_dir,
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


@pytest.fixture(scope="module")
def provisioned_hub_revision(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build a clean hub revision whose .runtime/venv is provisioned with Hub production env parity."""
    uv = shutil.which("uv")
    assert uv is not None, "uv executable is required to provision lockfile venv"

    base = tmp_path_factory.mktemp("hub_lockfile_rev")
    rev_dir = base / "installed" / "video-summarizer" / "revisions" / "rev-lockfile-001"
    skill_dir = rev_dir / "skill"
    shutil.copytree(
        SKILL_ROOT / "scripts",
        skill_dir / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    _copy_runtime_inputs(skill_dir)

    runtime_dir = rev_dir / ".runtime"
    runtime_dir.mkdir(parents=True)
    venv_dir = runtime_dir / "venv"

    with tempfile.TemporaryDirectory(prefix="shub-uv-cache-") as cache_dir:
        env = _sanitized_provision_env(cache_dir)
        subprocess.run(
            [
                uv,
                "venv",
                "--no-project",
                "--no-config",
                "--no-cache",
                "--python",
                ">=3.11",
                str(venv_dir),
            ],
            env=env,
            cwd=runtime_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        venv_py = _venv_python(venv_dir)
        assert venv_py.is_file()

        subprocess.run(
            [
                uv,
                "pip",
                "install",
                "--no-config",
                "--no-cache",
                "--python",
                str(venv_py),
                "--require-hashes",
                "--only-binary",
                ":all:",
                "--no-deps",
                "-r",
                str(skill_dir / "requirements.lock"),
            ],
            env=env,
            cwd=runtime_dir,
            check=True,
            capture_output=True,
            text=True,
        )

    verified_files = _probe_verified_files(venv_py, rev_dir, EXPECTED_VERIFY_IMPORTS)
    receipt_path = _write_receipt(runtime_dir, skill_dir, verified_files=verified_files)
    _write_hub_state_ledger(base, "video-summarizer", rev_dir.name, skill_dir, receipt_path)

    return {
        "hub_home": base,
        "rev_dir": rev_dir,
        "skill_dir": skill_dir,
        "runtime_dir": runtime_dir,
        "venv_dir": venv_dir,
        "venv_py": venv_py,
    }


def test_real_bundled_ffmpeg_compresses_synthetic_wav(tmp_path, provisioned_hub_revision):
    """Real end-to-end bundled imageio-ffmpeg transcode executed via provisioned .runtime/venv."""
    wav_path = tmp_path / "tone_440hz.wav"
    sample_rate = 16000
    duration_sec = 1
    num_frames = sample_rate * duration_sec
    freq_hz = 440.0

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(num_frames):
            sample = int(16000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))

    expected_orig_size = wav_path.stat().st_size
    skill_scripts = provisioned_hub_revision["skill_dir"] / "scripts"
    venv_py = provisioned_hub_revision["venv_py"]
    venv_dir = provisioned_hub_revision["venv_dir"]

    transcode_code = (
        "import json, pathlib, sys\n"
        f"sys.path.insert(0, {str(skill_scripts)!r})\n"
        "import imageio_ffmpeg\n"
        "from common import compress_audio_to_speech_mp3\n"
        "ffmpeg_exe = str(pathlib.Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve())\n"
        f"final_path, orig_size, new_size, compressed, warnings = compress_audio_to_speech_mp3(pathlib.Path({str(wav_path)!r}), bitrate='24k')\n"
        "print(json.dumps({\n"
        "    'ffmpeg_exe': ffmpeg_exe,\n"
        "    'final_path': str(final_path),\n"
        "    'orig_size': orig_size,\n"
        "    'new_size': new_size,\n"
        "    'compressed': compressed,\n"
        "    'warnings': warnings,\n"
        "}))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(
        [str(venv_py), "-I", "-B", "-c", transcode_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)

    assert Path(data["ffmpeg_exe"]).resolve().is_relative_to(venv_dir.resolve())
    final_path = Path(data["final_path"])
    assert data["compressed"] is True
    assert final_path.name == "audio.mp3"
    assert final_path == tmp_path / "audio.mp3"
    assert final_path.exists()
    assert data["orig_size"] == expected_orig_size
    assert data["new_size"] > 0
    assert data["new_size"] < data["orig_size"]
    assert final_path.stat().st_size == data["new_size"]
    assert data["warnings"] == []
    assert not wav_path.exists()


def test_isolated_lockfile_venv_imports_all_runtime_deps(provisioned_hub_revision):
    """Verify isolated -I -B execution in a clean lockfile venv with zero parent site-packages."""
    venv_py = provisioned_hub_revision["venv_py"]
    parent_sites = {
        str(Path(p).resolve())
        for key in ("purelib", "platlib")
        if (p := sysconfig.get_paths().get(key))
    }

    probe_code = (
        "import importlib, json, pathlib, sys\n"
        "import httpx, requests\n"
        "from urllib3.contrib.socks import SOCKSProxyManager\n"
        "with httpx.Client(proxy='socks5://127.0.0.1:1080', trust_env=False) as client:\n"
        "    assert client is not None\n"
        "socks_pm = SOCKSProxyManager('socks5h://127.0.0.1:1080')\n"
        "assert socks_pm is not None\n"
        "with requests.Session() as sess:\n"
        "    adapter = sess.get_adapter('https://www.youtube.com')\n"
        "    pm = adapter.proxy_manager_for('socks5h://127.0.0.1:1080')\n"
        "    assert isinstance(pm, SOCKSProxyManager)\n"
        "mods = ['httpx', 'socksio', 'socks', 'imageio_ffmpeg', 'yt_dlp', 'youtube_transcript_api']\n"
        "loaded = {m: str(pathlib.Path(importlib.import_module(m).__file__).resolve()) for m in mods}\n"
        "import imageio_ffmpeg\n"
        "ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()\n"
        "assert pathlib.Path(ffmpeg_exe).is_file()\n"
        "print(json.dumps({\n"
        "    'isolated': sys.flags.isolated,\n"
        "    'dont_write_bytecode': sys.flags.dont_write_bytecode,\n"
        "    'sys_path': [str(pathlib.Path(p).resolve()) for p in sys.path if p],\n"
        "    'loaded': loaded,\n"
        "    'ffmpeg_exe': ffmpeg_exe,\n"
        "}))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"

    proc = subprocess.run(
        [str(venv_py), "-I", "-B", "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["isolated"] == 1
    assert data["dont_write_bytecode"] == 1
    venv_root = provisioned_hub_revision["venv_dir"].resolve()
    assert not (set(data["sys_path"]) & parent_sites)
    for mod, mod_path in data["loaded"].items():
        assert Path(mod_path).is_relative_to(venv_root), f"{mod} loaded outside isolated venv: {mod_path}"
    assert Path(data["ffmpeg_exe"]).resolve().is_relative_to(venv_root)


def test_launcher_hub_revision_uses_sibling_runtime_isolated_and_sanitizes_env(tmp_path):
    fetch_code = (
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "    'executable': sys.executable,\n"
        "    'isolated': sys.flags.isolated,\n"
        "    'dont_write_bytecode': sys.flags.dont_write_bytecode,\n"
        "    'argv': sys.argv[1:],\n"
        "    'PYTHONPATH': os.environ.get('PYTHONPATH'),\n"
        "    'PYTHONHOME': os.environ.get('PYTHONHOME'),\n"
        "    'PYTHONSTARTUP': os.environ.get('PYTHONSTARTUP'),\n"
        "    'PYTHONUSERBASE': os.environ.get('PYTHONUSERBASE'),\n"
        "    'VIRTUAL_ENV': os.environ.get('VIRTUAL_ENV'),\n"
        "    'PYTHONDONTWRITEBYTECODE': os.environ.get('PYTHONDONTWRITEBYTECODE'),\n"
        "    'BILIBILI_SESSDATA': os.environ.get('BILIBILI_SESSDATA'),\n"
        "}))\n"
        "raise SystemExit(7)\n"
    )
    _, skill_scripts, runtime_dir = _setup_hub_revision_stub(
        tmp_path, "rev-test-001", fetch_code=fetch_code
    )
    expected_py = _venv_python(runtime_dir / "venv")

    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path / "injected_pypath")
    env["PYTHONHOME"] = str(tmp_path / "injected_pyhome")
    env["PYTHONSTARTUP"] = str(tmp_path / "injected_startup.py")
    env["PYTHONUSERBASE"] = str(tmp_path / "injected_userbase")
    env["VIRTUAL_ENV"] = str(tmp_path / "injected_venv")
    env["BILIBILI_SESSDATA"] = "preserved-session-value"

    neutral_cwd = tmp_path / "neutral"
    neutral_cwd.mkdir()

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--flag", "demo"],
        cwd=neutral_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 7, proc.stderr
    data = json.loads(proc.stdout)
    assert Path(data["executable"]).resolve() == expected_py.resolve()
    assert data["isolated"] == 1
    assert data["dont_write_bytecode"] == 1
    assert data["argv"] == ["--flag", "demo"]
    assert data["PYTHONPATH"] is None
    assert data["PYTHONHOME"] is None
    assert data["PYTHONSTARTUP"] is None
    assert data["PYTHONUSERBASE"] is None
    assert data["VIRTUAL_ENV"] is None
    assert data["PYTHONDONTWRITEBYTECODE"] == "1"
    assert data["BILIBILI_SESSDATA"] == "preserved-session-value"


def test_launcher_hub_revision_fails_closed_when_runtime_missing(tmp_path):
    revisions_root = tmp_path / "revisions"
    rev_dir = revisions_root / "rev-missing-001"
    skill_dir = rev_dir / "skill"
    skill_scripts = skill_dir / "scripts"
    skill_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, skill_scripts / "run.py")
    _copy_runtime_inputs(skill_dir)
    (skill_scripts / "fetch.py").write_text("raise AssertionError('must not execute')\n", encoding="utf-8")

    # Even if a stray skill/.venv exists, a hub revision must fail closed without falling back.
    _create_stub_venv(skill_dir / ".venv")

    before = sorted(p.relative_to(revisions_root).as_posix() for p in revisions_root.rglob("*"))
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    after = sorted(p.relative_to(revisions_root).as_posix() for p in revisions_root.rglob("*"))

    assert proc.returncode == 2
    assert proc.stdout == ""
    err_payload = json.loads(proc.stderr)
    assert "shub doctor --unit video-summarizer" in err_payload["error"]
    assert "shub update video-summarizer" in err_payload["error"]
    assert "shub install video-summarizer --dev" in err_payload["error"]
    assert after == before


def test_launcher_hub_revision_rejects_missing_or_empty_pyvenv_cfg(tmp_path):
    _, skill_scripts, runtime_dir = _setup_hub_revision_stub(tmp_path, "rev-no-cfg")
    venv_dir = runtime_dir / "venv"

    cfg = venv_dir / "pyvenv.cfg"
    cfg.unlink()
    proc_missing = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 2
    assert "pyvenv.cfg" in json.loads(proc_missing.stderr)["error"]

    cfg.write_bytes(b"")
    proc_empty = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty.returncode == 2
    assert "pyvenv.cfg" in json.loads(proc_empty.stderr)["error"]


def test_launcher_hub_revision_rejects_system_site_packages_in_pyvenv_cfg(tmp_path):
    rev_dir, skill_scripts, runtime_dir = _setup_hub_revision_stub(tmp_path, "rev-sys-site")
    cfg = runtime_dir / "venv" / "pyvenv.cfg"
    original = cfg.read_text(encoding="utf-8")
    tampered = re.sub(
        r"(?im)^include-system-site-packages\s*=.*$",
        "include-system-site-packages = true",
        original,
    )
    if "include-system-site-packages = true" not in tampered.lower():
        tampered += "\ninclude-system-site-packages = true\n"
    cfg.write_text(tampered, encoding="utf-8")

    # 1. Fails with stale pyvenv_cfg_sha256 AND system-site-packages check
    proc_stale = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_stale.returncode == 2
    assert "include-system-site-packages" in json.loads(proc_stale.stderr)["error"]

    # 2. Even if an attacker recomputes receipt pyvenv_cfg_sha256, it still fails closed.
    _write_receipt(runtime_dir, rev_dir / "skill")
    proc_rehashed = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rehashed.returncode == 2
    assert "include-system-site-packages" in json.loads(proc_rehashed.stderr)["error"]


def test_launcher_hub_revision_rejects_tampered_interpreter_bytes(tmp_path):
    rev_dir, skill_scripts, runtime_dir = _setup_hub_revision_stub(tmp_path, "rev-tamper-py")
    runtime_py = _venv_python(runtime_dir / "venv")

    if os.name == "nt":
        runtime_py.write_bytes(runtime_py.read_bytes() + b"\x00tamper")
    else:
        # Replace symlink with a fake executable script whose bytes differ from receipt python_sha256
        fake_py = runtime_dir / "venv" / "bin" / "python"
        fake_py.unlink()
        fake_py.write_bytes(b"#!/bin/sh\necho tampered\n")
        os.chmod(fake_py, 0o755)

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    err = json.loads(proc.stderr)["error"]
    assert "interpreter" in err or "python_realpath" in err


def test_launcher_hub_revision_rejects_tampered_receipt_sha256(tmp_path):
    # 1. Embedded receipt_sha256 mismatch
    rev_dir, skill_scripts, runtime_dir = _setup_hub_revision_stub(
        tmp_path,
        "rev-embedded-sha",
        fetch_code="print('ok')\n",
    )
    skill_dir = rev_dir / "skill"
    valid_embedded = _valid_receipt_payload(
        skill_dir, runtime_dir / "venv", include_embedded_digest=True
    )
    _write_receipt(runtime_dir, payload=valid_embedded)
    proc_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    bad_embedded = dict(valid_embedded, receipt_sha256="0" * 64)
    _write_receipt(runtime_dir, payload=bad_embedded)
    proc_bad_embedded = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_bad_embedded.returncode == 2
    assert "receipt_sha256" in json.loads(proc_bad_embedded.stderr)["error"]

    # 2. Real Hub state.json runtime_receipt_sha256 cross-check
    hub_home = tmp_path / "hub_home"
    unit_rev = hub_home / "installed" / "video-summarizer" / "revisions" / "dev-12345678"
    unit_skill = unit_rev / "skill"
    unit_scripts = unit_skill / "scripts"
    unit_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, unit_scripts / "run.py")
    _copy_runtime_inputs(unit_skill)
    (unit_scripts / "fetch.py").write_text("print('hub-ok')\n", encoding="utf-8")
    unit_runtime = unit_rev / ".runtime"
    unit_runtime.mkdir(parents=True)
    _create_stub_venv(unit_runtime / "venv")
    unit_vf = _seed_stub_verified_file(unit_rev, unit_runtime / "venv")
    receipt_path = _write_receipt(unit_runtime, unit_skill, verified_files=unit_vf)
    actual_receipt_sha = _sha256_file(receipt_path)

    ledger_path = hub_home / "state.json"

    # 2a. Missing state.json inside installed/<unit>/revisions/<rev>/skill must fail closed!
    proc_missing_ledger = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing_ledger.returncode == 2
    assert "state.json" in json.loads(proc_missing_ledger.stderr)["error"]

    # 2a-bis. Redirected state.json (junction/symlink) must fail closed!
    decoy_dir = tmp_path / "ledger_decoy"
    decoy_dir.mkdir()
    _create_dir_redirect(ledger_path, decoy_dir)
    proc_redirect_ledger = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_redirect_ledger.returncode == 2
    assert "state.json" in json.loads(proc_redirect_ledger.stderr)["error"]
    ledger_path.rmdir() if os.name == "nt" else ledger_path.unlink()

    # 2b. Binding missing string install_dir must fail closed!
    ledger_missing_install_dir = {
        "schema_version": 1,
        "hub_home": hub_home.as_posix(),
        "units": {
            "video-summarizer": {
                "hosts": {
                    "codex": {
                        "rev_id": "dev-12345678",
                        "spec_snapshot": {
                            "runtime_receipt_sha256": actual_receipt_sha,
                        },
                    }
                }
            }
        },
    }
    ledger_path.write_text(json.dumps(ledger_missing_install_dir, indent=2) + "\n", encoding="utf-8")
    proc_missing_install_dir = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing_install_dir.returncode == 2
    assert "not registered in hub state.json" in json.loads(proc_missing_install_dir.stderr)["error"]

    # 2c. Binding with mismatched install_dir must fail closed!
    ledger_wrong_install_dir = {
        "schema_version": 1,
        "hub_home": hub_home.as_posix(),
        "units": {
            "video-summarizer": {
                "hosts": {
                    "codex": {
                        "rev_id": "dev-12345678",
                        "install_dir": (tmp_path / "other_dir").as_posix(),
                        "spec_snapshot": {
                            "runtime_receipt_sha256": actual_receipt_sha,
                        },
                    }
                }
            }
        },
    }
    ledger_path.write_text(json.dumps(ledger_wrong_install_dir, indent=2) + "\n", encoding="utf-8")
    proc_wrong_install_dir = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_wrong_install_dir.returncode == 2
    assert "not registered in hub state.json" in json.loads(proc_wrong_install_dir.stderr)["error"]

    # 2c-bis. Strict ledger checks: bad schema_version (2 / True), missing/wrong hub_home, unrecognized host
    invalid_ledgers = [
        (
            {
                "schema_version": 2,
                "hub_home": hub_home.as_posix(),
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "codex": {
                                "rev_id": "dev-12345678",
                                "install_dir": unit_skill.as_posix(),
                                "spec_snapshot": {"runtime_receipt_sha256": actual_receipt_sha},
                            }
                        }
                    }
                },
            },
            "schema_version",
        ),
        (
            {
                "schema_version": True,
                "hub_home": hub_home.as_posix(),
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "codex": {
                                "rev_id": "dev-12345678",
                                "install_dir": unit_skill.as_posix(),
                                "spec_snapshot": {"runtime_receipt_sha256": actual_receipt_sha},
                            }
                        }
                    }
                },
            },
            "schema_version",
        ),
        (
            {
                "schema_version": 1,
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "codex": {
                                "rev_id": "dev-12345678",
                                "install_dir": unit_skill.as_posix(),
                                "spec_snapshot": {"runtime_receipt_sha256": actual_receipt_sha},
                            }
                        }
                    }
                },
            },
            "hub_home",
        ),
        (
            {
                "schema_version": 1,
                "hub_home": (tmp_path / "wrong_hub").as_posix(),
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "codex": {
                                "rev_id": "dev-12345678",
                                "install_dir": unit_skill.as_posix(),
                                "spec_snapshot": {"runtime_receipt_sha256": actual_receipt_sha},
                            }
                        }
                    }
                },
            },
            "hub_home",
        ),
        (
            {
                "schema_version": 1,
                "hub_home": hub_home.as_posix(),
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "unrecognized-host": {
                                "rev_id": "dev-12345678",
                                "install_dir": unit_skill.as_posix(),
                                "spec_snapshot": {"runtime_receipt_sha256": actual_receipt_sha},
                            }
                        }
                    }
                },
            },
            "not registered in hub state.json",
        ),
    ]
    for bad_ledger, expected_substr in invalid_ledgers:
        ledger_path.write_text(json.dumps(bad_ledger, indent=2) + "\n", encoding="utf-8")
        proc_invalid = subprocess.run(
            [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_invalid.returncode == 2
        assert expected_substr in json.loads(proc_invalid.stderr)["error"]

    # 2d. Exact binding match + digest match passes!
    ledger = {
        "schema_version": 1,
        "hub_home": hub_home.as_posix(),
        "units": {
            "video-summarizer": {
                "hosts": {
                    "codex": {
                        "rev_id": "dev-12345678",
                        "install_dir": unit_skill.as_posix(),
                        "spec_snapshot": {
                            "runtime_receipt_sha256": actual_receipt_sha,
                        },
                    }
                }
            }
        },
    }
    ledger_path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")

    proc_hub_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_hub_ok.returncode == 0, proc_hub_ok.stderr

    # 2e. Tamper state.json expected digest -> must fail closed with exit 2
    ledger["units"]["video-summarizer"]["hosts"]["codex"]["spec_snapshot"]["runtime_receipt_sha256"] = "f" * 64
    ledger_path.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")
    proc_hub_bad = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_hub_bad.returncode == 2
    assert "runtime_receipt_sha256" in json.loads(proc_hub_bad.stderr)["error"]


def test_launcher_hub_revision_rejects_tampered_lock_and_verified_files(tmp_path):
    rev_dir, skill_scripts, runtime_dir = _setup_hub_revision_stub(
        tmp_path, "rev-tamper-files", fetch_code="print('ok')\n"
    )
    skill_dir = rev_dir / "skill"
    venv_mod = runtime_dir / "venv" / "dummy_mod.py"
    venv_mod.write_text("VALUE = 1\n", encoding="utf-8")
    rel_mod = venv_mod.relative_to(rev_dir).as_posix()
    _write_receipt(
        runtime_dir,
        skill_dir,
        verified_files={rel_mod: _sha256_file(venv_mod)},
    )

    # 1. Valid verified_files passes
    proc_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr

    # 2. Tamper verified_files target inside .runtime/venv
    venv_mod.write_text("VALUE = 2\n", encoding="utf-8")
    proc_vf = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_vf.returncode == 2
    assert "verified_files" in json.loads(proc_vf.stderr)["error"]

    # 3. Omitting verified_files or supplying empty dict while verify_imports is non-empty must fail closed
    venv_mod.write_text("VALUE = 1\n", encoding="utf-8")
    _write_receipt(runtime_dir, skill_dir, omit_verified_files=True)
    proc_omitted_vf = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_omitted_vf.returncode == 2
    assert "verified_files" in json.loads(proc_omitted_vf.stderr)["error"]

    _write_receipt(runtime_dir, skill_dir, verified_files={})
    proc_empty_vf = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_empty_vf.returncode == 2
    assert "verified_files" in json.loads(proc_empty_vf.stderr)["error"]

    # 4. Restore valid verified_files and tamper requirements.lock
    _write_receipt(
        runtime_dir,
        skill_dir,
        verified_files={rel_mod: _sha256_file(venv_mod)},
    )
    lock_file = skill_dir / "requirements.lock"
    lock_file.write_text(lock_file.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    proc_lock = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_lock.returncode == 2
    assert "lockfile SHA-256 mismatch" in json.loads(proc_lock.stderr)["error"]


def test_launcher_hub_revision_rejects_out_dir_inside_revision(tmp_path):
    rev_dir, skill_scripts, _ = _setup_hub_revision_stub(
        tmp_path,
        "rev-outdir-guard",
        fetch_code="import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
    )
    skill_dir = rev_dir / "skill"
    external_out = tmp_path / "external_out"
    external_out.mkdir()

    blocked_cases = [
        (["https://example.test/v", "--out-dir", str(skill_dir)], tmp_path),
        (["https://example.test/v", f"--out-dir={skill_dir / 'sub'}"], tmp_path),
        (["https://example.test/v", "--out-dir", str(rev_dir)], tmp_path),
        (["https://example.test/v", f"--out-dir={rev_dir / '.runtime' / 'leak'}"], tmp_path),
        (["https://example.test/v", f"--out={skill_dir / 'abbrev'}"], tmp_path),
        (["https://example.test/v", "--out-dir", "."], skill_dir),
        (["https://example.test/v", "--out-dir", "../.runtime"], skill_dir),
    ]
    for cli_args, cwd in blocked_cases:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), *cli_args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args} in {cwd}, got {proc.returncode}"
        assert proc.stdout == ""
        err = json.loads(proc.stderr)["error"]
        assert "Refusing to write output inside immutable skill-hub revision" in err

    # External --out-dir must still be permitted
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(skill_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            str(external_out),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert json.loads(proc_ok.stdout)["argv"] == [
        "https://example.test/v",
        "--out-dir",
        str(external_out),
    ]

    # Full Hub installed/<unit>/revisions/<rev>/skill guard: block sibling revisions,
    # other installed units, and poisoned TMP/TEMP/TMPDIR when --out-dir is omitted.
    hub_home = tmp_path / "hub_guard"
    installed_root = hub_home / "installed"
    cur_rev = installed_root / "video-summarizer" / "revisions" / "rev-current"
    sib_rev = installed_root / "video-summarizer" / "revisions" / "rev-sibling"
    other_unit = installed_root / "other-unit" / "revisions" / "rev-001"
    sib_rev.mkdir(parents=True)
    other_unit.mkdir(parents=True)

    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    tree_blocked_explicit = [
        (["https://example.test/v", "--out-dir", str(sib_rev)], tmp_path),
        (["https://example.test/v", "--out-dir", str(installed_root)], tmp_path),
        (["https://example.test/v", "--out-dir", str(other_unit)], tmp_path),
        (["https://example.test/v", "--out-dir", "../../rev-sibling"], cur_skill),
    ]
    for cli_args, cwd in tree_blocked_explicit:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args}, got {proc.returncode}"
        assert proc.stdout == ""
        assert "immutable skill-hub revision" in json.loads(proc.stderr)["error"]

    # Poisoned default temp dir (TMP/TEMP/TMPDIR) when --out-dir is omitted or empty must fail closed
    # with ZERO filesystem probe/mutation inside the protected tree.
    for poisoned_tmp in (cur_rev, sib_rev, other_unit, installed_root):
        poisoned_env = dict(os.environ)
        for var in ("TMP", "TEMP", "TMPDIR"):
            poisoned_env[var] = str(poisoned_tmp)
        for cli_args in (["https://example.test/v"], ["https://example.test/v", "--out-dir", ""]):
            before_mtime = poisoned_tmp.stat().st_mtime_ns
            before_entries = sorted(p.name for p in poisoned_tmp.iterdir())
            proc_tmp = subprocess.run(
                [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
                cwd=tmp_path,
                env=poisoned_env,
                capture_output=True,
                text=True,
                check=False,
            )
            after_mtime = poisoned_tmp.stat().st_mtime_ns
            after_entries = sorted(p.name for p in poisoned_tmp.iterdir())
            assert proc_tmp.returncode == 2, f"Expected exit 2 for TEMP={poisoned_tmp} args={cli_args}"
            assert proc_tmp.stdout == ""
            assert "default temp output" in json.loads(proc_tmp.stderr)["error"]
            assert after_entries == before_entries
            assert after_mtime == before_mtime

    # Even if only TMPDIR is poisoned while TEMP/TMP are external, fail closed with zero probe.
    partial_poison_env = dict(os.environ)
    partial_poison_env["TMPDIR"] = str(sib_rev)
    partial_poison_env["TEMP"] = str(external_out)
    partial_poison_env["TMP"] = str(external_out)
    sib_mtime_before = sib_rev.stat().st_mtime_ns
    proc_partial = subprocess.run(
        [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), "https://example.test/v"],
        cwd=tmp_path,
        env=partial_poison_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_partial.returncode == 2
    assert "default temp output" in json.loads(proc_partial.stderr)["error"]
    assert sib_rev.stat().st_mtime_ns == sib_mtime_before

    # Clean external TEMP with omitted --out-dir must succeed
    clean_env = dict(os.environ)
    for var in ("TMP", "TEMP", "TMPDIR"):
        clean_env[var] = str(external_out)
    proc_clean_tmp = subprocess.run(
        [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), "https://example.test/v"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_clean_tmp.returncode == 0, proc_clean_tmp.stderr


def test_launcher_canonicalizes_env_and_tilde_out_dir_cookies_and_sanitizes_xdg_cache(tmp_path):
    hub_home = tmp_path / "hub_canon"
    installed_root = hub_home / "installed"
    cur_rev = installed_root / "video-summarizer" / "revisions" / "rev-canon-001"
    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'xdg_cache': os.environ.get('XDG_CACHE_HOME')}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    external_out = tmp_path / "safe_media_out"
    external_out.mkdir()
    external_cookies = tmp_path / "safe_cookies.txt"
    external_cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    # 1. --out-dir expanding env var or ~ into protected revision must fail closed (exit 2)
    poison_env = dict(os.environ)
    poison_env["MEDIA_OUT"] = str(cur_skill / "leak")
    poison_env["HOME"] = str(cur_rev)
    poison_env["USERPROFILE"] = str(cur_rev)
    blocked_env_cases = [
        ["https://example.test/v", "--out-dir", "$MEDIA_OUT"],
        ["https://example.test/v", "--out-dir=${MEDIA_OUT}"],
        ["https://example.test/v", "--out-dir", "~/sub"],
        ["https://example.test/v", "--cookies", str(cur_skill / "cookies.txt")],
        ["https://example.test/v", "--cookies=$MEDIA_OUT"],
        ["https://example.test/v", "--cookies", "~/cookies.txt"],
    ]
    if os.name == "nt":
        blocked_env_cases.append(["https://example.test/v", "--out-dir", "%MEDIA_OUT%"])
    for cli_args in blocked_env_cases:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
            cwd=tmp_path,
            env=poison_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args}, got {proc.returncode}"
        assert proc.stdout == ""
        assert "immutable skill-hub revision" in json.loads(proc.stderr)["error"]

    # 2. Safe external $MEDIA_OUT and --cookies are canonicalized in child argv, AND poisoned
    # XDG_CACHE_HOME inside protected_roots is redirected outside protected_roots.
    safe_env = dict(os.environ)
    safe_env["MEDIA_OUT"] = str(external_out)
    safe_env["COOKIE_FILE"] = str(external_cookies)
    safe_env["XDG_CACHE_HOME"] = str(cur_skill / ".cache")
    proc_ok = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(cur_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            "$MEDIA_OUT",
            "--cookies",
            "$COOKIE_FILE",
        ],
        cwd=tmp_path,
        env=safe_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    payload = json.loads(proc_ok.stdout)
    assert payload["argv"] == [
        "https://example.test/v",
        "--out-dir",
        str(external_out.resolve()),
        "--cookies",
        str(external_cookies.resolve()),
    ]
    xdg_cache = payload["xdg_cache"]
    if xdg_cache is not None:
        resolved_xdg = Path(xdg_cache).resolve()
        assert not resolved_xdg.is_relative_to(installed_root.resolve())


def test_launcher_handles_deeply_nested_json_and_nul_bytes_without_traceback(tmp_path):
    hub_home = tmp_path / "hub_malformed"
    unit_rev = hub_home / "installed" / "video-summarizer" / "revisions" / "rev-malformed-001"
    unit_skill = unit_rev / "skill"
    unit_scripts = unit_skill / "scripts"
    unit_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, unit_scripts / "run.py")
    _copy_runtime_inputs(unit_skill)
    (unit_scripts / "fetch.py").write_text("raise AssertionError('must not execute')\n", encoding="utf-8")
    unit_runtime = unit_rev / ".runtime"
    unit_runtime.mkdir(parents=True)
    _create_stub_venv(unit_runtime / "venv")
    unit_vf = _seed_stub_verified_file(unit_rev, unit_runtime / "venv")
    receipt_path = _write_receipt(unit_runtime, unit_skill, verified_files=unit_vf)
    receipt_backup = receipt_path.read_bytes()
    ledger_path = hub_home / "state.json"

    deeply_nested = "[" * 5000 + "]" * 5000

    # 1. Deeply nested receipt.json -> clean exit 2 + JSON stderr, no RecursionError traceback
    receipt_path.write_text(deeply_nested, encoding="utf-8")
    proc_rec_receipt = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rec_receipt.returncode == 2
    assert "Traceback" not in proc_rec_receipt.stderr
    assert "receipt.json" in json.loads(proc_rec_receipt.stderr)["error"]

    # 2. Deeply nested state.json -> clean exit 2 + JSON stderr, no RecursionError traceback
    receipt_path.write_bytes(receipt_backup)
    ledger_path.write_text(deeply_nested, encoding="utf-8")
    proc_rec_ledger = subprocess.run(
        [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_rec_ledger.returncode == 2
    assert "Traceback" not in proc_rec_ledger.stderr
    assert "state.json" in json.loads(proc_rec_ledger.stderr)["error"]

    # 3. NUL byte in state.json hub_home and install_dir -> clean exit 2 + JSON stderr, no ValueError traceback
    actual_sha = _sha256_bytes(receipt_backup)
    for bad_ledger, expected_substr in (
        (
            {
                "schema_version": 1,
                "hub_home": f"{hub_home.as_posix()}\x00evil",
                "units": {},
            },
            "hub_home",
        ),
        (
            {
                "schema_version": 1,
                "hub_home": hub_home.as_posix(),
                "units": {
                    "video-summarizer": {
                        "hosts": {
                            "codex": {
                                "rev_id": unit_rev.name,
                                "install_dir": f"{unit_skill.as_posix()}\x00evil",
                                "spec_snapshot": {"runtime_receipt_sha256": actual_sha},
                            }
                        }
                    }
                },
            },
            "install_dir",
        ),
    ):
        ledger_path.write_text(json.dumps(bad_ledger), encoding="utf-8")
        proc_nul = subprocess.run(
            [sys.executable, "-I", "-B", str(unit_scripts / "run.py")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_nul.returncode == 2
        assert "Traceback" not in proc_nul.stderr
        assert expected_substr in json.loads(proc_nul.stderr)["error"]


def test_launcher_has_no_hardcoded_windows_drive_literals():
    source = RUN_PY.read_text(encoding="utf-8")
    assert not re.search(r"[A-Za-z]:\\(?:temp|tmp)", source, re.IGNORECASE)


def test_launcher_hub_layout_case_folding_and_incomplete_layout_rejection(tmp_path):
    # 1. Incomplete managed layout: sibling state.json next to revisions/ without installed/<unit>/
    incomplete_hub = tmp_path / "incomplete_hub"
    inc_rev, inc_scripts, _ = _setup_hub_revision_stub(
        incomplete_hub, "rev-incomplete", fetch_code="print('should-not-run')\n"
    )
    (incomplete_hub / "state.json").write_text('{"schema_version": 1}\n', encoding="utf-8")
    proc_inc = subprocess.run(
        [sys.executable, "-I", "-B", str(inc_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_inc.returncode == 2
    assert "incomplete managed hub layout" in json.loads(proc_inc.stderr)["error"]

    # 2. Incomplete managed layout: installed/revisions/<rev>/skill (missing <unit>)
    missing_unit_hub = tmp_path / "missing_unit_hub" / "installed"
    _, mu_scripts, _ = _setup_hub_revision_stub(
        missing_unit_hub, "rev-missing-unit", fetch_code="print('should-not-run')\n"
    )
    proc_mu = subprocess.run(
        [sys.executable, "-I", "-B", str(mu_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_mu.returncode == 2
    assert "incomplete managed hub layout" in json.loads(proc_mu.stderr)["error"]

    # 3. Case-folded Installed/Revisions/Skill on Windows still enforces state.json AND protects Installed/
    if os.name == "nt":
        cased_hub = tmp_path / "cased_hub"
        cased_installed = cased_hub / "Installed"
        cased_rev = cased_installed / "video-summarizer" / "Revisions" / "rev-cased-001"
        cased_skill = cased_rev / "Skill"
        cased_scripts = cased_skill / "scripts"
        cased_scripts.mkdir(parents=True)
        shutil.copy2(RUN_PY, cased_scripts / "run.py")
        _copy_runtime_inputs(cased_skill)
        (cased_scripts / "fetch.py").write_text("print('cased-ok')\n", encoding="utf-8")
        cased_runtime = cased_rev / ".runtime"
        cased_runtime.mkdir(parents=True)
        _create_stub_venv(cased_runtime / "venv")
        cased_vf = _seed_stub_verified_file(cased_rev, cased_runtime / "venv")
        cased_receipt = _write_receipt(cased_runtime, cased_skill, verified_files=cased_vf)

        # Without state.json, case-folded Installed/ must still be recognized as a Hub home and fail closed
        proc_no_ledger = subprocess.run(
            [sys.executable, "-I", "-B", str(cased_scripts / "run.py")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_no_ledger.returncode == 2
        assert "state.json" in json.loads(proc_no_ledger.stderr)["error"]

        # With valid state.json, external run passes, while --out-dir inside Installed/ is blocked
        _write_hub_state_ledger(cased_hub, "video-summarizer", cased_rev.name, cased_skill, cased_receipt)
        proc_ok = subprocess.run(
            [sys.executable, "-I", "-B", str(cased_scripts / "run.py")],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_ok.returncode == 0, proc_ok.stderr
        assert "cased-ok" in proc_ok.stdout

        proc_blocked = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(cased_scripts / "run.py"),
                "https://example.test/v",
                "--out-dir",
                str(cased_installed / "other-unit"),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_blocked.returncode == 2
        assert "immutable skill-hub revision" in json.loads(proc_blocked.stderr)["error"]


def test_launcher_hub_revision_rejects_redirected_runtime(tmp_path):
    rev_dir = tmp_path / "revisions" / "rev-symlink-001"
    skill_dir = rev_dir / "skill"
    skill_scripts = skill_dir / "scripts"
    skill_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, skill_scripts / "run.py")
    _copy_runtime_inputs(skill_dir)
    (skill_scripts / "fetch.py").write_text("raise AssertionError('must not execute')\n", encoding="utf-8")

    external_runtime = tmp_path / "external_runtime"
    external_runtime.mkdir()
    _create_stub_venv(external_runtime / "venv")
    _write_receipt(external_runtime, skill_dir)

    _create_dir_redirect(rev_dir / ".runtime", external_runtime)

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    err_payload = json.loads(proc.stderr)
    assert "redirected" in err_payload["error"]
    assert "shub doctor --unit video-summarizer" in err_payload["error"]


def test_launcher_hub_revision_rejects_wrong_os_receipt(tmp_path):
    rev_dir, skill_scripts, runtime_dir = _setup_hub_revision_stub(tmp_path, "rev-wrong-os")
    bad = _valid_receipt_payload(rev_dir / "skill", runtime_dir / "venv")
    bad["platform"] = "wrong-os"
    _write_receipt(runtime_dir, payload=bad)

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    err_payload = json.loads(proc.stderr)
    assert "platform mismatch" in err_payload["error"]
    assert "shub doctor --unit video-summarizer" in err_payload["error"]


@pytest.mark.parametrize(
    "raw_receipt",
    [
        "{not-valid-json",
        "[]",
        json.dumps({"schema_version": 2, "kind": "python-uv", "platform": sys.platform}),
        json.dumps({"schema_version": True, "kind": "python-uv", "platform": sys.platform}),
        json.dumps({"schema_version": 1, "kind": "pip", "platform": sys.platform}),
    ],
)
def test_launcher_hub_revision_rejects_malformed_receipt(tmp_path, raw_receipt):
    _, skill_scripts, runtime_dir = _setup_hub_revision_stub(tmp_path, "rev-bad-receipt")
    (runtime_dir / "receipt.json").write_text(raw_receipt, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py"), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    err_payload = json.loads(proc.stderr)
    assert "receipt.json" in err_payload["error"]
    assert "shub doctor --unit video-summarizer" in err_payload["error"]


def test_launcher_non_hub_checkout_uses_local_venv_and_ignores_sibling_runtime(tmp_path):
    workspace = tmp_path / "workspace"
    skill_dir = workspace / "video-summarizer"
    skill_scripts = skill_dir / "scripts"
    skill_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, skill_scripts / "run.py")
    _copy_runtime_inputs(skill_dir)
    (skill_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'executable': sys.executable}))\n",
        encoding="utf-8",
    )

    # Plant an unrelated sibling ../.runtime with valid receipt + venv.
    sibling_runtime = workspace / ".runtime"
    sibling_runtime.mkdir(parents=True)
    sibling_py = _create_stub_venv(sibling_runtime / "venv")
    _write_receipt(sibling_runtime, skill_dir)

    # 1. Without local .venv, non-hub checkout must fail closed rather than trust ../.runtime.
    proc_missing = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 2
    assert proc_missing.stdout == ""

    # 2. Local .venv without pyvenv.cfg must also fail closed.
    local_venv = skill_dir / ".venv"
    local_py = _create_stub_venv(local_venv)
    cfg = local_venv / "pyvenv.cfg"
    cfg_backup = cfg.read_bytes()
    cfg.unlink()

    proc_broken_local = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_broken_local.returncode == 2
    assert "pyvenv.cfg" in json.loads(proc_broken_local.stderr)["error"]

    # 3. With a valid local .venv, launcher must use local .venv (never sibling ../.runtime).
    cfg.write_bytes(cfg_backup)
    proc_ok = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_scripts / "run.py")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    actual_py = Path(json.loads(proc_ok.stdout)["executable"]).resolve()
    assert actual_py == local_py.resolve()
    assert actual_py != sibling_py.resolve()


def test_launcher_neutral_cwd_help_works_with_real_fetch(tmp_path, provisioned_hub_revision):
    skill_dir = provisioned_hub_revision["skill_dir"]
    neutral_cwd = tmp_path / "somewhere_else"
    neutral_cwd.mkdir()

    env = dict(os.environ)
    env["PYTHONPATH"] = str(tmp_path / "poisoned_pypath")
    env["VIRTUAL_ENV"] = str(tmp_path / "poisoned_venv")

    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(skill_dir / "scripts" / "run.py"), "--help"],
        cwd=neutral_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "Fetch video metadata and subtitle/audio" in proc.stdout
    assert "--force-audio" in proc.stdout


def test_provisioned_venv_ytdlp_outtmpl_preserves_mixed_dollar_and_percent(
    tmp_path, provisioned_hub_revision
):
    """Verify build_ytdlp_outtmpl against the real pinned yt-dlp inside the provisioned lockfile venv."""
    skill_scripts = provisioned_hub_revision["skill_dir"] / "scripts"
    venv_py = provisioned_hub_revision["venv_py"]
    cases = [
        "cash$_%TEST_PATH%",
        "out_$a_%ENV%",
        "out_%(FOO)s_$FOO_%FOO%",
        "%FOO%_$FOO",
    ]
    probe_code = (
        "import json, os, pathlib, sys\n"
        f"sys.path.insert(0, {str(skill_scripts)!r})\n"
        "import yt_dlp\n"
        "from common import build_ytdlp_outtmpl\n"
        "os.environ['TEST_PATH'] = 'EXPANDED_TEST'\n"
        "os.environ['ENV'] = 'EXPANDED_ENV'\n"
        "os.environ['FOO'] = 'EXPANDED_FOO'\n"
        "os.environ['a'] = 'EXPANDED_A'\n"
        f"base = pathlib.Path({str(tmp_path)!r})\n"
        f"cases = {cases!r}\n"
        "results = {}\n"
        "for name in cases:\n"
        "    d = base / name\n"
        "    d.mkdir(exist_ok=True)\n"
        "    tmpl = build_ytdlp_outtmpl(d, 'audio_dl_00112233.%(ext)s')\n"
        "    with yt_dlp.YoutubeDL({'quiet': True, 'cachedir': False, 'outtmpl': tmpl}) as ydl:\n"
        "        prepared = pathlib.Path(ydl.prepare_filename({'id': 'V1', 'ext': 'm4a', 'FOO': 'TMPL_FOO'}))\n"
        "    results[name] = {\n"
        "        'expected': str(d.resolve()),\n"
        "        'actual': str(prepared.parent),\n"
        "        'filename': prepared.name,\n"
        "    }\n"
        "print(json.dumps(results))\n"
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONUSERBASE", "VIRTUAL_ENV"}
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [str(venv_py), "-I", "-B", "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    results = json.loads(proc.stdout)
    for name in cases:
        assert results[name]["actual"] == results[name]["expected"], results[name]
        assert results[name]["filename"] == "audio_dl_00112233.m4a"


def test_launcher_does_not_swallow_flags_and_canonicalizes_standalone_paths(
    tmp_path, provisioned_hub_revision
):
    # 1. Real Hub run.py + real fetch.py argparse rejects missing option values cleanly
    #    instead of swallowing --force-audio or --help as literal paths.
    skill_dir = provisioned_hub_revision["skill_dir"]
    for bad_args in (
        ["https://example.test/v", "--out-dir", "--force-audio"],
        ["https://example.test/v", "--cookies", "--force-audio"],
        ["--out-dir", "--help"],
    ):
        proc_bad = subprocess.run(
            [sys.executable, "-I", "-B", str(skill_dir / "scripts" / "run.py"), *bad_args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_bad.returncode == 2, f"Expected argparse exit 2 for {bad_args}, got {proc_bad.returncode}"
        assert "expected one argument" in proc_bad.stderr
        assert not (tmp_path / "--force-audio").exists()
        assert not (tmp_path / "--help").exists()

    # 2. Standalone (non-hub) checkout expands ~ and env vars for --out-dir and --cookies,
    #    without applying Hub protected-root refusal.
    standalone_skill = tmp_path / "standalone" / "video-summarizer"
    standalone_scripts = standalone_skill / "scripts"
    standalone_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, standalone_scripts / "run.py")
    _copy_runtime_inputs(standalone_skill)
    (standalone_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    _create_stub_venv(standalone_skill / ".venv")

    fake_home = tmp_path / "standalone_home"
    fake_home.mkdir()
    cookie_file = tmp_path / "standalone_cookies.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    env["USERPROFILE"] = str(fake_home)
    env["STANDALONE_COOKIES"] = str(cookie_file)

    proc_standalone = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(standalone_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            "~/media_out",
            "--cookies",
            "$STANDALONE_COOKIES",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_standalone.returncode == 0, proc_standalone.stderr
    assert json.loads(proc_standalone.stdout)["argv"] == [
        "https://example.test/v",
        "--out-dir",
        str((fake_home / "media_out").resolve()),
        "--cookies",
        str(cookie_file.resolve()),
    ]

    # Standalone mode allows --out-dir inside local checkout (protected roots are Hub-only).
    local_out = standalone_skill / "local_work"
    proc_local_allowed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(standalone_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            str(local_out),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_local_allowed.returncode == 0, proc_local_allowed.stderr
    assert json.loads(proc_local_allowed.stdout)["argv"] == [
        "https://example.test/v",
        "--out-dir",
        str(local_out.resolve()),
    ]


def test_launcher_handles_space_containing_dash_prefixed_paths(tmp_path):
    # 1. Hub mode: space-containing dash-prefixed tokens (which argparse treats as VALUES, not flags)
    #    must be resolved and rejected fail-closed with exit 2 when pointing into protected roots.
    hub_home = tmp_path / "hub_space_flag"
    installed_root = hub_home / "installed"
    cur_rev = installed_root / "video-summarizer" / "revisions" / "rev-space-001"
    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    sep = os.sep
    traverse_out = (
        f"-a b{sep}..{sep}installed{sep}video-summarizer{sep}revisions"
        f"{sep}{cur_rev.name}{sep}skill{sep}leak"
    )
    traverse_cookies = (
        f"-a b{sep}..{sep}installed{sep}video-summarizer{sep}revisions"
        f"{sep}{cur_rev.name}{sep}skill{sep}cookies.txt"
    )
    blocked_cases = [
        (["https://example.test/v", "--out-dir", traverse_out], hub_home),
        (["https://example.test/v", "--out-dir", "-a b"], cur_skill),
        (["https://example.test/v", "--cookies", traverse_cookies], hub_home),
    ]
    for cli_args, cwd in blocked_cases:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args} in {cwd}, got {proc.returncode}"
        assert proc.stdout == ""
        assert "immutable skill-hub revision" in json.loads(proc.stderr)["error"]

    # 2. Standalone mode: space-containing dash-prefixed values expand env vars and resolve cleanly,
    #    while recognized option flags with '=' and spaces (e.g. '--out-dir=foo bar') are NOT swallowed.
    standalone_skill = tmp_path / "standalone_space" / "video-summarizer"
    standalone_scripts = standalone_skill / "scripts"
    standalone_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, standalone_scripts / "run.py")
    _copy_runtime_inputs(standalone_skill)
    (standalone_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    _create_stub_venv(standalone_skill / ".venv")

    env = dict(os.environ)
    env["SPACE_SUB"] = "media_leaf"
    env["SPACE_CK"] = "ck.txt"
    work_cwd = tmp_path / "work_space"
    work_cwd.mkdir()

    proc_standalone = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(standalone_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            f"-a b{sep}$SPACE_SUB",
            "--cookies",
            f"-a b{sep}$SPACE_CK",
        ],
        cwd=work_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_standalone.returncode == 0, proc_standalone.stderr
    assert json.loads(proc_standalone.stdout)["argv"] == [
        "https://example.test/v",
        "--out-dir",
        str((work_cwd / "-a b" / "media_leaf").resolve()),
        "--cookies",
        str((work_cwd / "-a b" / "ck.txt").resolve()),
    ]


def test_launcher_option_flag_classification_matches_fetch_argparse(tmp_path, monkeypatch):
    import argparse
    import contextlib
    import importlib.util
    import io

    run_spec = importlib.util.spec_from_file_location("_video_summarizer_run_parity", RUN_PY)
    assert run_spec is not None and run_spec.loader is not None
    run_mod = importlib.util.module_from_spec(run_spec)
    monkeypatch.setitem(sys.modules, run_spec.name, run_mod)
    run_spec.loader.exec_module(run_mod)

    fetch_path = SKILL_ROOT / "scripts" / "fetch.py"
    fetch_spec = importlib.util.spec_from_file_location("_video_summarizer_fetch_parity", fetch_path)
    assert fetch_spec is not None and fetch_spec.loader is not None
    fetch_mod = importlib.util.module_from_spec(fetch_spec)
    monkeypatch.setitem(sys.modules, fetch_spec.name, fetch_mod)
    fetch_spec.loader.exec_module(fetch_mod)

    fetch_parser = fetch_mod.build_parser()
    assert set(run_mod._FETCH_OPTION_PARSER._option_string_actions.keys()) == set(
        fetch_parser._option_string_actions.keys()
    )

    adversarial_tokens = [
        "",
        "normal",
        "-",
        "--",
        "---",
        "--=",
        "--=foo",
        "--=foo bar",
        "-=media dir",
        "-= a",
        "-=foo",
        "-a",
        "-a b",
        "-a=b",
        "-a=b c",
        "-1",
        "-1\n",
        "-1.5",
        "-1.5\n",
        "-.5",
        "-.5\n",
        "-1.",
        "-1\nfoo",
        "-1 x",
        "-h",
        "-hx",
        "-h x",
        "-h=x",
        "-h=x y",
        "--h",
        "--he",
        "--help",
        "--help=x y",
        "--o",
        "--out",
        "--out-dir",
        "--out-dir=x y",
        "--o=x y",
        "--c",
        "--cookies",
        "--cookies=x y",
        "--force-audio",
        "--no-compress",
        "--unknown",
        "--unknown=x y",
        "--unknown x",
        "-x",
        "-x y",
    ]

    for tok in adversarial_tokens:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            try:
                expected_optional = fetch_parser._parse_optional(tok) is not None
            except (SystemExit, argparse.ArgumentError):
                expected_optional = True
            try:
                ns = fetch_parser.parse_args(["https://example.test/v", "--out-dir", tok])
                accepted_as_value = ns.out_dir == tok
            except SystemExit:
                accepted_as_value = False

        actual = run_mod._looks_like_option_flag(tok)
        assert actual is expected_optional, (
            f"Flag classification mismatch for {tok!r}: "
            f"_looks_like_option_flag={actual}, fetch._parse_optional={expected_optional}"
        )
        assert actual is (not accepted_as_value), (
            f"parse_args parity mismatch for {tok!r}: "
            f"_looks_like_option_flag={actual}, accepted_as_value={accepted_as_value}"
        )

    # Also verify Hub fail-closed behavior for -1\n and -=media dir traversal into protected roots.
    hub_home = tmp_path / "hub_argparse_parity"
    cur_rev = hub_home / "installed" / "video-summarizer" / "revisions" / "rev-parity-001"
    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    sep = os.sep
    eq_space_traverse = (
        f"-=media dir{sep}..{sep}installed{sep}video-summarizer{sep}revisions"
        f"{sep}{cur_rev.name}{sep}skill{sep}leak"
    )
    for cli_args, cwd in (
        (["https://example.test/v", "--out-dir", "-1\n"], cur_skill),
        (["https://example.test/v", "--cookies", "-1\n"], cur_skill),
        (["https://example.test/v", "--out-dir", eq_space_traverse], hub_home),
        (["https://example.test/v", "--cookies", eq_space_traverse], hub_home),
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args} in {cwd}, got {proc.returncode}"
        assert proc.stdout == ""
        assert "immutable skill-hub revision" in json.loads(proc.stderr)["error"]


def test_launcher_canonicalizes_cross_version_ambiguous_dash_eq_paths(
    tmp_path, monkeypatch, provisioned_hub_revision
):
    import importlib.util

    fetch_path = SKILL_ROOT / "scripts" / "fetch.py"
    fetch_spec = importlib.util.spec_from_file_location("_video_summarizer_fetch_dash_eq", fetch_path)
    assert fetch_spec is not None and fetch_spec.loader is not None
    fetch_mod = importlib.util.module_from_spec(fetch_spec)
    monkeypatch.setitem(sys.modules, fetch_spec.name, fetch_mod)
    fetch_spec.loader.exec_module(fetch_mod)

    # 1. Hub mode: ambiguous '-=my files/$RUN' is canonicalized into unambiguous '--out-dir=<abs>'
    #    and '--cookies=<abs>' when external, and still rejected with exit 2 when expanding into
    #    protected roots.
    hub_home = tmp_path / "hub_dash_eq"
    cur_rev = hub_home / "installed" / "video-summarizer" / "revisions" / "rev-dasheq-001"
    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    work_cwd = tmp_path / "work_dash_eq"
    work_cwd.mkdir()
    sep = os.sep
    env = dict(os.environ)
    env["RUN_LEAF"] = "expanded_run"
    env["CK_LEAF"] = "expanded_ck.txt"
    env["HUB_LEAK_SUB"] = f"..{sep}installed{sep}video-summarizer{sep}revisions{sep}{cur_rev.name}{sep}skill{sep}leak"

    proc_hub_ok = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(cur_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            f"-=my files{sep}$RUN_LEAF",
            "--cookies",
            f"-=my files{sep}$CK_LEAF",
        ],
        cwd=work_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_hub_ok.returncode == 0, proc_hub_ok.stderr
    expected_out = str((work_cwd / "-=my files" / "expanded_run").resolve())
    expected_ck = str((work_cwd / "-=my files" / "expanded_ck.txt").resolve())
    hub_argv = json.loads(proc_hub_ok.stdout)["argv"]
    assert hub_argv == [
        "https://example.test/v",
        f"--out-dir={expected_out}",
        f"--cookies={expected_ck}",
    ]
    parsed_hub = fetch_mod.build_parser().parse_args(hub_argv)
    assert parsed_hub.out_dir == expected_out
    assert parsed_hub.cookies == expected_ck

    # Expanding into protected Hub roots via env var inside '-=my files/$HUB_LEAK_SUB' must fail closed.
    for flag in ("--out-dir", "--cookies"):
        proc_blocked = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(cur_scripts / "run.py"),
                "https://example.test/v",
                flag,
                f"-=my files{sep}$HUB_LEAK_SUB",
            ],
            cwd=hub_home,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_blocked.returncode == 2
        assert proc_blocked.stdout == ""
        assert "immutable skill-hub revision" in json.loads(proc_blocked.stderr)["error"]

    # 2. Standalone mode produces the exact same canonical '--flag=<abs>' rewriting.
    standalone_skill = tmp_path / "standalone_dash_eq" / "video-summarizer"
    standalone_scripts = standalone_skill / "scripts"
    standalone_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, standalone_scripts / "run.py")
    _copy_runtime_inputs(standalone_skill)
    (standalone_scripts / "fetch.py").write_text(
        "import json, sys; print(json.dumps({'argv': sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    _create_stub_venv(standalone_skill / ".venv")

    proc_standalone = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(standalone_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            f"-=my files{sep}$RUN_LEAF",
            "--cookies",
            f"-=my files{sep}$CK_LEAF",
        ],
        cwd=work_cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_standalone.returncode == 0, proc_standalone.stderr
    assert json.loads(proc_standalone.stdout)["argv"] == hub_argv

    # 3. Non-ambiguous option flags (e.g. '--help', '-=nospace/$RUN_LEAF') are NEVER rewritten.
    real_skill_dir = provisioned_hub_revision["skill_dir"]
    for rejected_args in (
        ["--out-dir", "--help"],
        ["https://example.test/v", "--out-dir", f"-=nospace{sep}$RUN_LEAF"],
        ["https://example.test/v", "--cookies", f"-=nospace{sep}$CK_LEAF"],
    ):
        proc_reject = subprocess.run(
            [sys.executable, "-I", "-B", str(real_skill_dir / "scripts" / "run.py"), *rejected_args],
            cwd=work_cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_reject.returncode == 2
        assert "expected one argument" in proc_reject.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path test")
def test_launcher_blocks_windows_extended_length_paths_into_protected_roots(tmp_path, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("_video_summarizer_run_mod", RUN_PY)
    assert spec is not None and spec.loader is not None
    run_mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, run_mod)
    spec.loader.exec_module(run_mod)

    # Unit check for \\?\UNC\ and \\?\ prefix stripping
    assert run_mod._strip_win_extended_prefix(r"\\?\UNC\fileserver\share\hub") == r"\\fileserver\share\hub"
    assert run_mod._strip_win_extended_prefix(r"//?/unc/fileserver/share/hub") == r"\\fileserver\share\hub"
    sample_local = str((tmp_path / "Hub" / "installed").resolve())
    assert run_mod._strip_win_extended_prefix("\\\\?\\" + sample_local) == sample_local

    hub_home = tmp_path / "hub_ext_path"
    installed_root = hub_home / "installed"
    cur_rev = installed_root / "video-summarizer" / "revisions" / "rev-ext-001"
    cur_skill = cur_rev / "skill"
    cur_scripts = cur_skill / "scripts"
    cur_scripts.mkdir(parents=True)
    shutil.copy2(RUN_PY, cur_scripts / "run.py")
    _copy_runtime_inputs(cur_skill)
    (cur_scripts / "fetch.py").write_text(
        "import json, os, sys; print(json.dumps({'argv': sys.argv[1:], 'xdg_cache': os.environ.get('XDG_CACHE_HOME')}))\n",
        encoding="utf-8",
    )
    cur_runtime = cur_rev / ".runtime"
    cur_runtime.mkdir(parents=True)
    _create_stub_venv(cur_runtime / "venv")
    cur_vf = _seed_stub_verified_file(cur_rev, cur_runtime / "venv")
    cur_receipt = _write_receipt(cur_runtime, cur_skill, verified_files=cur_vf)
    _write_hub_state_ledger(hub_home, "video-summarizer", cur_rev.name, cur_skill, cur_receipt)

    ext_skill = "\\\\?\\" + str(cur_skill.resolve())
    ext_installed = "\\\\?\\" + str(installed_root.resolve())
    ext_out_leak = "\\\\?\\" + str((cur_skill / "leak").resolve())
    ext_cookies_leak = "\\\\?\\" + str((cur_skill / "cookies.txt").resolve())

    for cli_args in (
        ["https://example.test/v", "--out-dir", ext_out_leak],
        ["https://example.test/v", f"--out-dir={ext_installed}\\other"],
        ["https://example.test/v", "--cookies", ext_cookies_leak],
        ["https://example.test/v", f"--cookies={ext_skill}\\ck.txt"],
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), *cli_args],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"Expected exit 2 for {cli_args}, got {proc.returncode}"
        assert "immutable skill-hub revision" in json.loads(proc.stderr)["error"]

    # Extended-length poisoned TEMP/TMP/TMPDIR must fail closed with zero probe.
    poison_tmp_env = dict(os.environ)
    for var in ("TMP", "TEMP", "TMPDIR"):
        poison_tmp_env[var] = ext_skill
    proc_tmp = subprocess.run(
        [sys.executable, "-I", "-B", str(cur_scripts / "run.py"), "https://example.test/v"],
        cwd=tmp_path,
        env=poison_tmp_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_tmp.returncode == 2
    assert "default temp output" in json.loads(proc_tmp.stderr)["error"]

    # Extended-length poisoned XDG_CACHE_HOME must be redirected outside installed_root.
    external_out = tmp_path / "ext_safe_out"
    external_out.mkdir()
    cache_env = dict(os.environ)
    cache_env["XDG_CACHE_HOME"] = "\\\\?\\" + str((cur_skill / ".cache").resolve())
    proc_cache = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(cur_scripts / "run.py"),
            "https://example.test/v",
            "--out-dir",
            str(external_out),
        ],
        cwd=tmp_path,
        env=cache_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_cache.returncode == 0, proc_cache.stderr
    xdg_cache = json.loads(proc_cache.stdout)["xdg_cache"]
    if xdg_cache is not None:
        assert not run_mod._path_is_protected(Path(xdg_cache), (installed_root,))


def test_runtime_manifest_and_lockfile_self_check():
    manifest_path = SKILL_ROOT / "skill-runtime.toml"
    lock_path = SKILL_ROOT / "requirements.lock"
    uv_lock_path = SKILL_ROOT / "uv.lock"

    assert manifest_path.is_file()
    assert lock_path.is_file()
    assert not uv_lock_path.exists()

    manifest_raw = manifest_path.read_bytes()
    assert b"\r" not in manifest_raw
    manifest = tomllib.loads(manifest_raw.decode("utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["kind"] == "python-uv"
    assert manifest["python"] == ">=3.11"
    assert manifest["lock"] == "requirements.lock"
    assert manifest["verify_imports"] == EXPECTED_VERIFY_IMPORTS
    assert manifest["timeout_sec"] == 240

    lock_raw = lock_path.read_bytes()
    assert b"\r" not in lock_raw
    lock_text = lock_raw.decode("utf-8")
    assert "http://" not in lock_text.lower()
    assert "https://" not in lock_text.lower()
    assert "tsinghua" not in lock_text.lower()

    req_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[^\s;\\]+(?:\s*;\s*[^\\]+)?\s*\\$")
    hash_re = re.compile(r"^--hash=sha256:[0-9a-f]{64}(?:\s*\\)?$")

    lines = [
        line.strip()
        for line in lock_text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert lines, "requirements.lock must not be empty"
    assert not lines[-1].endswith("\\"), "requirements.lock must not end with a trailing backslash"

    idx = 0
    pkg_names: set[str] = set()
    while idx < len(lines):
        line = lines[idx]
        assert not line.startswith("-"), f"Unexpected pip option before requirement: {line}"
        assert req_re.match(line), f"Requirement must be exact-pinned with continuation: {line}"
        pkg_names.add(line.split("==", 1)[0].lower())
        idx += 1

        hash_count = 0
        terminated = False
        while idx < len(lines) and lines[idx].startswith("--hash="):
            assert hash_re.match(lines[idx]), f"Invalid sha256 hash line: {lines[idx]}"
            has_cont = lines[idx].endswith("\\")
            hash_count += 1
            idx += 1
            if not has_cont:
                terminated = True
                break
        assert hash_count >= 1, f"Requirement missing --hash=sha256 lines: {line}"
        assert terminated, f"Requirement did not end with a non-continued --hash=sha256 line: {line}"

    assert {"httpx", "socksio", "pysocks", "imageio-ffmpeg", "yt-dlp", "youtube-transcript-api"} <= pkg_names

    try:
        from skill_hub.runtime import validate_lock as hub_validate_lock
    except ImportError:
        hub_validate_lock = None
    if hub_validate_lock is not None:
        digest = hub_validate_lock(SKILL_ROOT, lock_path)
        assert re.fullmatch(r"[0-9a-f]{64}", digest)
