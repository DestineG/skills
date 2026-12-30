import os
from pathlib import Path
import subprocess

import imageio_ffmpeg
import pytest

from common import compress_audio_to_speech_mp3


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    def transcode(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"mp3")
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(subprocess, "run", transcode)


@pytest.mark.parametrize("filename", ["audio.m4a", "audio.mp3"])
def test_locked_destination_preserves_original(tmp_path, monkeypatch, fake_ffmpeg, filename):
    original = tmp_path / filename
    original.write_bytes(b"original")
    target = tmp_path / "audio.mp3"
    if original != target:
        target.write_bytes(b"previous")

    def locked(src, dst):
        assert Path(src).parent == tmp_path
        assert Path(src).read_bytes() == b"mp3"
        assert Path(dst) == target
        assert original.read_bytes() == b"original"
        raise PermissionError("destination locked")

    monkeypatch.setattr(os, "replace", locked)
    path, before, after, compressed, warnings = compress_audio_to_speech_mp3(original)

    assert path == original and path.read_bytes() == b"original"
    assert before == after == len(b"original")
    assert not compressed and "destination locked" in warnings[0]
    assert set(tmp_path.iterdir()) == {original, target}
    if original != target:
        assert target.read_bytes() == b"previous"


def test_failed_transcode_discards_partial_mp3(tmp_path, monkeypatch, fake_ffmpeg):
    original = tmp_path / "audio.m4a"
    original.write_bytes(b"original")

    def fail(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(cmd, 1, stderr="invalid input")

    monkeypatch.setattr(subprocess, "run", fail)
    path, before, after, compressed, warnings = compress_audio_to_speech_mp3(original)

    assert path == original and path.read_bytes() == b"original"
    assert not compressed and "invalid input" in warnings[0]
    assert before == after == len(b"original")
    assert list(tmp_path.iterdir()) == [original]


@pytest.mark.parametrize(
    "filename,locked", [("audio.mp3", False), ("audio.m4a", False), ("audio.m4a", True)]
)
def test_success_returns_mp3_even_if_cleanup_fails(tmp_path, monkeypatch, fake_ffmpeg, filename, locked):
    original = tmp_path / filename
    original.write_bytes(b"original")
    if locked:
        unlink = Path.unlink

        def locked_unlink(path, **kwargs):
            if path == original:
                raise PermissionError("source locked")
            return unlink(path, **kwargs)

        monkeypatch.setattr(Path, "unlink", locked_unlink)

    path, before, after, compressed, warnings = compress_audio_to_speech_mp3(original)

    assert path == tmp_path / "audio.mp3" and path.read_bytes() == b"mp3"
    assert compressed and (before, after) == (len(b"original"), len(b"mp3"))
    if locked:
        assert "source locked" in warnings[0]
        assert original.read_bytes() == b"original"
    else:
        assert not warnings
        assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("filename", ["audio_dl_1234abcd.m4a", "audio_dl_5678ef01.mp3"])
def test_unique_download_stem_preserves_preexisting_audio_mp3(tmp_path, fake_ffmpeg, filename):
    existing = tmp_path / "audio.mp3"
    existing.write_bytes(b"preexisting-audio")
    downloaded = tmp_path / filename
    downloaded.write_bytes(b"downloaded-audio")

    path, before, after, compressed, warnings = compress_audio_to_speech_mp3(downloaded)

    expected_out = downloaded.with_suffix(".mp3")
    assert path == expected_out
    assert path.read_bytes() == b"mp3"
    assert compressed and not warnings
    assert (before, after) == (len(b"downloaded-audio"), len(b"mp3"))
    assert existing.read_bytes() == b"preexisting-audio"
    assert set(tmp_path.iterdir()) == {existing, expected_out}
