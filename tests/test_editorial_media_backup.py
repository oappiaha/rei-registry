import importlib.util
import os
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "media_backup", Path(__file__).parents[1] / "tools/event-ops/content_media_backup.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_streaming_backup_restore_and_tamper(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    photo = "a" * 32 + ".webp"
    (source / photo).write_bytes(b"photo")
    folder = source / "videos" / ("b" * 32)
    folder.mkdir(parents=True)
    raw = os.urandom(module.CHUNK + 1024)
    (folder / "film.mp4").write_bytes(raw)
    (folder / "poster.webp").write_bytes(b"poster")
    (folder / "original").write_bytes(b"private original")
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    dest = tmp_path / "encrypted"
    assert module.backup(source, dest, key)["videos"] == 1
    assert module.backup(source, dest, key)["verified"]
    restored = tmp_path / "restored"
    assert module.restore(dest, restored, key) == {"restored": 1, "videos": 1}
    assert (restored / "videos" / ("b" * 32) / "film.mp4").read_bytes() == raw
    assert not (restored / "videos" / ("b" * 32) / "original").exists()
    blob = dest / ("videos_" + "b" * 32 + "_film.mp4.enc")
    ciphertext = bytearray(blob.read_bytes())
    ciphertext[len(ciphertext) // 2] ^= 1
    blob.write_bytes(ciphertext)
    with pytest.raises(module.InvalidTag):
        module.restore(dest, tmp_path / "tampered", key)
    with pytest.raises(module.InvalidTag):
        module.backup(source, dest, key)


def test_truncated_video_and_symlink_refused(tmp_path):
    source = tmp_path / "source"
    folder = source / "videos" / ("c" * 32)
    folder.mkdir(parents=True)
    (folder / "film.mp4").write_bytes(b"a movie")
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    dest = tmp_path / "encrypted"
    module.backup(source, dest, key)
    blob = next(dest.glob("*film.mp4.enc"))
    blob.write_bytes(blob.read_bytes()[:-28])
    with pytest.raises(ValueError):
        module.restore(dest, tmp_path / "restored", key)
    (folder / "film.mp4").unlink()
    (folder / "film.mp4").symlink_to(key)
    with pytest.raises(OSError):
        module.backup(source, tmp_path / "second", key)
