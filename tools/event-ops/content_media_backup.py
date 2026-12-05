"""Incremental encrypted backup of immutable editorial photos; no app credentials needed.

Run after the database backup. Retain all blobs: older DB snapshots may reference them.
Use restore into an empty directory, then copy matching photos alongside a restored DB.
"""

import argparse
import hashlib
import json
import os
import re
import struct
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"REIMEDIA1\n"
NAME = re.compile(r"[a-f0-9]{32}\.webp")
LIMIT = 20 * 1024 * 1024
VIDEO_NAME = re.compile(r"videos/[a-f0-9]{32}/(?:film\.mp4|poster\.webp)")
VIDEO_MAGIC = b"REIMEDIA2\n"
CHUNK = 4 * 1024 * 1024
VIDEO_LIMIT = 2 * 1024 * 1024 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read(path, limit=LIMIT):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file_limit")
    return data


def write(path, data):
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
    ) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def seal(aes, name, data):
    nonce = os.urandom(12)
    return MAGIC + nonce + aes.encrypt(nonce, data, name.encode())


def unseal(aes, name, data):
    if not data.startswith(MAGIC):
        raise ValueError("bad_format")
    n = len(MAGIC)
    return aes.decrypt(data[n : n + 12], data[n + 12 :], name.encode())


def video_paths(source):
    for folder in sorted((source / "videos").glob("*")):
        if (
            folder.is_symlink()
            or not folder.is_dir()
            or not re.fullmatch(r"[a-f0-9]{32}", folder.name)
        ):
            continue
        for filename in ("film.mp4", "poster.webp"):
            path = folder / filename
            if path.exists():
                yield path, path.relative_to(source).as_posix()


def seal_video(aes, name, source, target):
    """Independently authenticated bounded chunks, including an authenticated EOF."""
    digest = hashlib.sha256()
    size = 0
    with (
        os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src,
        os.fdopen(
            os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
        ) as dest,
    ):
        dest.write(VIDEO_MAGIC)
        index = 0
        while True:
            data = src.read(CHUNK)
            size += len(data)
            if size > VIDEO_LIMIT:
                raise ValueError("video_file_limit")
            digest.update(data)
            nonce = os.urandom(12)
            sealed = nonce + aes.encrypt(nonce, data, f"{name}:{index}".encode())
            dest.write(struct.pack(">I", len(sealed)))
            dest.write(sealed)
            index += 1
            if not data:
                break
        dest.flush()
        os.fsync(dest.fileno())
    return {"sha256": digest.hexdigest(), "bytes": size}


def unseal_video(aes, name, source, dest=None):
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
        if src.read(len(VIDEO_MAGIC)) != VIDEO_MAGIC:
            raise ValueError("bad_video_format")
        index = 0
        while True:
            length = src.read(4)
            if len(length) != 4:
                raise ValueError("truncated_video")
            length = struct.unpack(">I", length)[0]
            if not 28 <= length <= CHUNK + 28:
                raise ValueError("bad_video_chunk")
            data = src.read(length)
            if len(data) != length:
                raise ValueError("truncated_video")
            plain = aes.decrypt(data[:12], data[12:], f"{name}:{index}".encode())
            if not plain:
                if src.read(1):
                    raise ValueError("trailing_video_data")
                break
            size += len(plain)
            if size > VIDEO_LIMIT:
                raise ValueError("video_file_limit")
            digest.update(plain)
            if dest:
                dest.write(plain)
            index += 1
    return {"sha256": digest.hexdigest(), "bytes": size}


def file_digest(path):
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src:
        while data := src.read(CHUNK):
            size += len(data)
            if size > VIDEO_LIMIT:
                raise ValueError("video_file_limit")
            digest.update(data)
    return {"sha256": digest.hexdigest(), "bytes": size}


def backup(source, dest, key):
    aes = AESGCM(read(key, 32))
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    records = {}
    for path in sorted(source.glob("*.webp")):
        if not NAME.fullmatch(path.name):
            raise ValueError("unexpected_photo_name")
        data = read(path)
        target = dest / (path.name + ".enc")
        if not target.exists():
            temp = dest / (path.name + ".partial-" + os.urandom(6).hex())
            write(temp, seal(aes, path.name, data))
            temp.replace(target)
        if unseal(aes, path.name, read(target)) != data:
            raise ValueError("photo_backup_mismatch")
        records[path.name] = {"sha256": sha(data), "bytes": len(data)}
    videos = {}
    for path, name in video_paths(source):
        target = dest / (name.replace("/", "_") + ".enc")
        expected = file_digest(path)
        if not target.exists():
            temp = target.with_name(target.name + ".partial-" + os.urandom(6).hex())
            try:
                seal_video(aes, name, path, temp)
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
        if unseal_video(aes, name, target) != expected:
            raise ValueError("video_backup_mismatch")
        videos[name] = expected
    manifest = json.dumps(
        {"format": 2, "photos": records, "videos": videos}, sort_keys=True
    ).encode()
    temp = dest / ("manifest-" + os.urandom(6).hex())
    write(temp, seal(aes, "manifest", manifest))
    temp.replace(dest / "manifest.enc")
    report = {
        "completed_at": datetime.now(UTC).isoformat(),
        "photos": len(records),
        "videos": sum(name.endswith("film.mp4") for name in videos),
        "bytes": sum(r["bytes"] for r in [*records.values(), *videos.values()]),
        "verified": True,
    }
    temp = dest / ("status-" + os.urandom(6).hex())
    write(temp, json.dumps(report).encode())
    temp.replace(dest / "latest.json")
    return report


def restore(source, dest, key):
    if dest.exists():
        raise ValueError("restore_destination_must_be_new")
    aes = AESGCM(read(key, 32))
    manifest = json.loads(unseal(aes, "manifest", read(source / "manifest.enc")))
    dest.mkdir(mode=0o700, parents=True)
    for name, meta in manifest["photos"].items():
        if not NAME.fullmatch(name):
            raise ValueError("invalid_photo_name")
        data = unseal(aes, name, read(source / (name + ".enc")))
        if sha(data) != meta["sha256"] or len(data) != meta["bytes"]:
            raise ValueError("restore_integrity")
        write(dest / name, data)
    for name, meta in manifest.get("videos", {}).items():
        if not VIDEO_NAME.fullmatch(name):
            raise ValueError("invalid_video_name")
        target = dest / name
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(
            os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb"
        ) as f:
            actual = unseal_video(aes, name, source / (name.replace("/", "_") + ".enc"), f)
            f.flush()
            os.fsync(f.fileno())
        if actual != meta:
            raise ValueError("restore_video_integrity")
    return {
        "restored": len(manifest["photos"]),
        "videos": sum(name.endswith("film.mp4") for name in manifest.get("videos", {})),
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["backup", "restore"])
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--dest", type=Path, required=True)
    p.add_argument("--key", type=Path, required=True)
    args = p.parse_args()
    try:
        result = (backup if args.mode == "backup" else restore)(args.source, args.dest, args.key)
    except (OSError, ValueError, TypeError, KeyError, InvalidTag) as exc:
        print(json.dumps({"status": "failed", "type": type(exc).__name__}))
        raise SystemExit(1) from None
    print(json.dumps(result))
