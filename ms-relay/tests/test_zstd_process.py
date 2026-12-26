"""The external zstd fallback streams through pipes in both directions."""

import subprocess
import sys
from unittest.mock import Mock

import pytest

from ms_relay import packer
from ms_relay.errors import RelayError


@pytest.mark.parametrize("phase", ["read", "write", "wait"])
def test_zstd_timeout_kills_and_reaps_even_with_blocked_pipe(
    tmp_path, monkeypatch, phase
):
    popen = subprocess.Popen
    children = []

    def hang(argv, **kwargs):
        # A finite sleep makes a missing watchdog fail without hanging pytest.
        child = popen([sys.executable, "-c", "import time; time.sleep(5)"], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(packer, "zstd_backend", lambda: "zstd")
    monkeypatch.setattr(packer, "_ZSTD_TIMEOUT", 0.2)
    monkeypatch.setattr(subprocess, "Popen", hang)
    write = phase != "read"
    with (tmp_path / "volume").open("w+b") as raw:
        stream = packer.HashWriter(raw) if write else raw
        with (
            pytest.raises(RelayError, match="zstd timed out") as error,
            packer.codec(stream, "zstd", write) as pipe,
        ):
            if phase == "read":
                pipe.read(1)
            elif phase == "write":
                pipe.write(b"x" * (4 << 20))
        assert error.value.exit_code == 6
        assert pipe.closed
        assert len(children) == 1 and children[0].returncode not in (None, 0)


@pytest.fixture
def child(monkeypatch):
    child = Mock(returncode=None)
    monkeypatch.setattr(packer, "zstd_backend", lambda: "zstd")
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=child))
    return child


def test_zstd_nonzero_exit_still_means_integrity_failure(child):
    child.wait.return_value = 1
    with (
        pytest.raises(RelayError, match="zstd failed") as error,
        packer.codec(Mock(), "zstd", False),
    ):
        pass
    assert error.value.exit_code == 7
    child.stdout.close.assert_called_once_with()
    child.kill.assert_not_called()


def test_zstd_wait_timeout_uses_bounded_reap(child):
    child.wait.side_effect = [subprocess.TimeoutExpired("zstd", 1), -9]
    with (
        pytest.raises(RelayError, match="zstd timed out") as error,
        packer.codec(Mock(), "zstd", False),
    ):
        pass
    assert error.value.exit_code == 6
    child.kill.assert_called_once_with()
    assert len(child.wait.call_args_list) == 2
    for call in child.wait.call_args_list:
        assert 0 < call.kwargs["timeout"] < float("inf")


def test_zstd_cleanup_keeps_original_failure(child):
    child.stdin.close.side_effect = BrokenPipeError()
    child.kill.side_effect = OSError()
    child.wait.side_effect = subprocess.TimeoutExpired("zstd", 1)
    original = RelayError(8, "unsafe source")
    with pytest.raises(RelayError) as error, packer.codec(Mock(), "zstd", True):
        raise original
    assert error.value is original
    child.kill.assert_called_once_with()
    child.wait.assert_called_once()
    child.stdin.close.assert_called_once_with()


def test_volume_cleanup_keeps_primary_error(tmp_path, monkeypatch):
    part = {
        "members": [],
        "size_bytes": 1,
        "remote_path": "data/parts/000000.part",
        "file_relpath": "source",
        "offset_bytes": 0,
    }
    original = RelayError(7, "source changed")
    source = Mock()
    source.verify.side_effect = original
    unlink = type(tmp_path).unlink

    def fail_cleanup(path, **kwargs):
        if path.name == "000000.part":
            raise OSError("locked")
        unlink(path, **kwargs)

    monkeypatch.setattr(type(tmp_path), "unlink", fail_cleanup)
    with (
        pytest.raises(RelayError) as error,
        packer.volume(tmp_path, part, {"source": source}, "none", False),
    ):
        pytest.fail("volume unexpectedly published")
    assert error.value is original
