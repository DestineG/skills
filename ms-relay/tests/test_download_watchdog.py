from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from ms_relay import transfer


@pytest.mark.parametrize(
    "sizes, expected_deadline",
    [
        ([6, 6, 6, 6, 6], 5),  # touches and same-size rewrites
        ([6, 5, 4, 3, 2], 5),  # shrink
        ([6, 2, 6, 2, 6], 5),  # regrowth below the high-water mark
        ([1, 2, 3, 4, 5], 9),  # positive growth
        ([5, 10, 11, 12, 13], 10),  # a single 2x verification window
    ],
)
def test_payload_growth_deadlines(tmp_path, monkeypatch, sizes, expected_deadline):
    tick = 0
    monkeypatch.setattr(transfer, "time", SimpleNamespace(monotonic=lambda: tick))
    part = tmp_path / "data/parts/000000.part.incomplete"
    part.parent.mkdir(parents=True)

    def wait(seconds):
        nonlocal tick
        assert seconds == 1
        tick += 1
        assert tick < 15
        part.write_bytes(b"x" * sizes[min(tick - 1, len(sizes) - 1)])
        part.touch()
        (part.parent / "metadata").write_bytes(b"x" * tick)
        (tmp_path / "cache.lock").write_bytes(b"x" * tick)
        return False

    assert not transfer._wait_for_download(
        wait, tmp_path, "data/parts/000000.part", {"size_bytes": 10}, 4, 1
    )
    assert tick == expected_deadline


def test_parallel_payload_excludes_merge_copy(tmp_path):
    name = "000000.tar.gz"
    for suffix in ("_0_3", "_4_7", ".parallel_tmp", ".lock"):
        (tmp_path / (name + suffix)).write_bytes(b"abcd")
    assert transfer._payload_bytes(tmp_path, name) == 8


def test_unresponsive_process_killed_then_reaped():
    process = Mock()
    process.is_alive.side_effect = [True, True, False]
    process.terminate.side_effect = OSError()
    transfer._reap_download(process)
    assert process.method_calls == [
        call.is_alive(),
        call.terminate(),
        call.join(2),
        call.is_alive(),
        call.kill(),
        call.join(5),
        call.is_alive(),
        call.close(),
    ]


def test_failure_to_reap_preserves_private_directory(tmp_path):
    process = Mock()
    process.is_alive.return_value = True
    with (
        pytest.raises(transfer.RelayError) as error,
        transfer._attempt_folder(tmp_path) as folder,
    ):
        transfer._reap_download(process)
    assert error.value.exit_code == 8 and not error.value.retryable
    assert folder.exists()
    process.close.assert_not_called()
