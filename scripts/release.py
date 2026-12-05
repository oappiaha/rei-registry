"""Deterministic release bundle: an allowlisted, secret-scanned, byte-reproducible source tarball.

`build` packs only the runtime source (app/, scripts/, alembic/, alembic.ini, pyproject.toml,
uv.lock and the launch runbook) with fixed ownership, modes and timestamps, plus a RELEASE.json
manifest of per-file sha256. It refuses, writing nothing, when the selection contains a symlink,
a dotfile, a key/env/dump-like name, a recognisable provider credential, or the value of any
secret currently set in the environment or in the source root's `.env`. `verify` extracts a
bundle into a new directory with tarfile's `data` filter and checks every byte against the
manifest. No hosting target, registry or network is involved; output is one JSON line.

    python -m scripts.release build --out DIR
    python -m scripts.release verify BUNDLE --extract NEW-DIR
"""

import argparse
import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import stat
import sys
import tarfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
FORMAT = "rei-release/1"
MANIFEST = "RELEASE.json"
TREES = ("app", "scripts", "alembic")
FILES = ("alembic.ini", "pyproject.toml", "uv.lock")
OPTIONAL = ("docs/LAUNCH-OPERATIONS.md",)
SKIP_DIRS = {"__pycache__"}
SKIP_FILES = {".DS_Store"}
SKIP_SUFFIXES = (".pyc", ".pyo")
# Immutable public gazetteer, already used by the Atlas. Never include runtime databases.
PUBLIC_DATA = {
    "app/data/cities.sqlite": "5d9bc7eaeeb9fee6183400e8894e5c8fb938f69664ea0701ab048ec8a1ec048e",
}
DENIED_NAMES = (
    ".*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.crt",
    "id_rsa*",
    "id_ed25519*",
    "*.dump",
    "*.sql",
    "*.sqlite*",
    "*.db",
    "*.log",
    "providers.env",
    "*.env",
    "*secret*",
    "*credential*",
)
CREDENTIAL_PATTERNS = {
    "shopify_token": re.compile(rb"shp(?:at|ss|ca|pa)_[0-9a-fA-F]{32}"),
    "resend_key": re.compile(rb"\bre_[A-Za-z0-9]{8,}_[A-Za-z0-9]{16,}"),
    "klaviyo_private_key": re.compile(rb"\bpk_[0-9a-f]{30,}"),
    "private_key_block": re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "aws_access_key": re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    "dsn_password": re.compile(rb"postgres(?:ql)?(?:\+\w+)?://[^/\s:@'\"]+:[^@\s'\"]+@"),
}
SECRET_ENV = (
    "APP_SECRET",
    "DATABASE_URL",
    "RESEND_API_KEY",
    "SHOPIFY_WEBHOOK_SECRET",
    "SHOPIFY_ADMIN_TOKEN",
    "SHOPIFY_CLIENT_SECRET",
    "MARKETING_API_KEY",
)
MIN_SECRET_LENGTH = 12
EPOCH = 0


class Refused(Exception):
    def __init__(self, reason, **detail):
        super().__init__(reason)
        self.reason, self.detail = reason, detail


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def select_files(root=ROOT):
    """Sorted relative paths of the allowlisted runtime source; refuses anything suspicious."""
    chosen = []
    for tree in TREES:
        base = root / tree
        if not base.is_dir() or base.is_symlink():
            raise Refused("missing_source", path=tree)
        for current, dirs, files in os.walk(base, followlinks=False):
            for name in list(dirs):
                full = Path(current) / name
                if name in SKIP_DIRS:
                    dirs.remove(name)
                elif full.is_symlink():
                    raise Refused("symlink_in_source", path=str(full.relative_to(root)))
            for name in files:
                full = Path(current) / name
                if name in SKIP_FILES or name.endswith(SKIP_SUFFIXES):
                    continue
                chosen.append(full.relative_to(root).as_posix())
    chosen.extend(FILES)
    for name in OPTIONAL:
        if (root / name).exists():
            chosen.append(name)
    for path in chosen:
        full = root / path
        info = os.lstat(full)
        if stat.S_ISLNK(info.st_mode):
            raise Refused("symlink_in_source", path=path)
        if not stat.S_ISREG(info.st_mode):
            raise Refused("not_regular_file", path=path)
        if path in PUBLIC_DATA:
            if hashlib.sha256(full.read_bytes()).hexdigest() != PUBLIC_DATA[path]:
                raise Refused("public_data_changed", path=path)
            continue
        for part in Path(path).parts:
            if any(fnmatch.fnmatch(part.lower(), pattern) for pattern in DENIED_NAMES):
                raise Refused("denied_file_name", path=path)
    return sorted(set(chosen))


def secret_values(root=ROOT, environ=None):
    """Values that must never appear in a bundle: secrets set in the environment or `.env`."""
    environ = os.environ if environ is None else environ
    values = {environ.get(name) for name in SECRET_ENV}
    env_file = root / ".env"
    if env_file.is_file() and not env_file.is_symlink():
        values |= {value for value in dotenv_values(env_file).values()}
    return {value.encode() for value in values if value and len(value.strip()) >= MIN_SECRET_LENGTH}


def scan(path, data, secrets):
    for kind, pattern in CREDENTIAL_PATTERNS.items():
        if pattern.search(data):
            raise Refused("credential_pattern", path=path, kind=kind)
    if any(secret in data for secret in secrets):
        raise Refused("secret_value_in_source", path=path)


def revision_head(root=ROOT):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    config.set_main_option("path_separator", "os")
    heads = ScriptDirectory.from_config(config).get_heads()
    if len(heads) != 1:
        raise Refused("source_multiple_heads")
    return heads[0]


def manifest_for(files):
    return sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode())


def _member(name, data, mode):
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = len(data), mode, EPOCH
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.type = tarfile.REGTYPE
    return info


def build(out, root=ROOT, environ=None):
    paths = select_files(root)
    secrets = secret_values(root, environ)
    contents, modes, files = {}, {}, {}
    for path in paths:
        data = (root / path).read_bytes()
        scan(path, data, secrets)
        contents[path] = data
        modes[path] = 0o755 if os.stat(root / path).st_mode & 0o111 else 0o644
        files[path] = sha256(data)
    digest = manifest_for(files)
    manifest = {
        "format": FORMAT,
        "schema_revision": revision_head(root),
        "source_digest": digest,
        "files": files,
    }
    manifest_bytes = (json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode()
    raw = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=EPOCH, compresslevel=9) as gz,
        tarfile.open(fileobj=gz, mode="w", format=tarfile.USTAR_FORMAT) as tar,
    ):
        tar.addfile(_member(MANIFEST, manifest_bytes, 0o644), io.BytesIO(manifest_bytes))
        for path in paths:
            tar.addfile(_member(path, contents[path], modes[path]), io.BytesIO(contents[path]))
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"rei-registry-{digest[:16]}.tar.gz"
    payload = raw.getvalue()
    if target.exists():
        if target.read_bytes() != payload:
            raise Refused("bundle_exists_with_different_bytes")
    else:
        temp = target.with_name(target.name + ".tmp")
        with open(temp, "xb") as file:
            file.write(payload)
        os.replace(temp, target)
    return {
        "status": "built",
        "bundle": str(target),
        "sha256": sha256(payload),
        "source_digest": digest,
        "schema_revision": manifest["schema_revision"],
        "files": len(paths),
    }


def verify(bundle, extract):
    extract = Path(extract)
    if extract.exists():
        raise Refused("extract_target_exists")
    with tarfile.open(bundle, mode="r:gz") as tar:
        members = tar.getmembers()
        names = [member.name for member in members]
        if len(set(names)) != len(names):
            raise Refused("duplicate_member")
        if any(not member.isreg() for member in members):
            raise Refused("non_regular_member")
        extract.mkdir(parents=True, mode=0o700)
        tar.extractall(extract, filter="data")
    manifest = json.loads((extract / MANIFEST).read_text())
    if manifest.get("format") != FORMAT:
        raise Refused("unknown_format")
    files = manifest["files"]
    if manifest_for(files) != manifest["source_digest"]:
        raise Refused("manifest_digest_mismatch")
    present = sorted(
        {path.relative_to(extract).as_posix() for path in extract.rglob("*") if path.is_file()}
        - {MANIFEST}
    )
    if present != sorted(files):
        raise Refused("file_set_mismatch")
    for path, expected in files.items():
        if sha256((extract / path).read_bytes()) != expected:
            raise Refused("file_hash_mismatch", path=path)
    return {
        "status": "verified",
        "extracted": str(extract),
        "source_digest": manifest["source_digest"],
        "schema_revision": manifest["schema_revision"],
        "files": len(files),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m scripts.release", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--out", required=True)
    v = sub.add_parser("verify")
    v.add_argument("bundle")
    v.add_argument("--extract", required=True)
    args = parser.parse_args(argv)
    try:
        body = build(args.out) if args.command == "build" else verify(args.bundle, args.extract)
    except Refused as exc:
        print(json.dumps({"status": "refused", "reason": exc.reason, **exc.detail}), flush=True)
        return 2
    print(json.dumps(body, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
