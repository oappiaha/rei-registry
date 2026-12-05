"""Copy encrypted editorial photo backups to the operator Mac, checking every hash.

Invoked by the existing offsite backup job. Does not fetch plaintext images or keys.
"""

import hashlib
import json
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

ROOT = Path.home() / "Library/Application Support/rei-registry-backups"
SSH = ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "root@137.184.211.55"]
REMOTE = "/var/lib/rei-backup/media"


def run(args):
    return subprocess.run(args, check=True, capture_output=True, timeout=90).stdout


def pull():
    os.umask(0o077)
    dest = ROOT / "media"
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    code = """from pathlib import Path
import json,hashlib
r=Path('/var/lib/rei-backup/media')
files={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in r.glob('*.enc') if p.is_file() and not p.is_symlink()}
print(json.dumps({'files':files,'status':json.loads((r/'latest.json').read_text())}))
"""
    data = json.loads(run(SSH + ["python3 -c " + shlex.quote(code)]))
    if "manifest.enc" not in data["files"] or not data["status"]["verified"]:
        raise ValueError("incomplete_media_backup")
    copied = 0
    # Manifest last so it never references blobs that haven't arrived yet.
    for name in sorted(data["files"], key=lambda n: n == "manifest.enc"):
        if name != "manifest.enc" and not re.fullmatch(r"[a-f0-9]{32}\.webp\.enc", name):
            raise ValueError("invalid_backup_name")
        path = dest / name
        digest = data["files"][name]
        if (
            path.is_file()
            and not path.is_symlink()
            and hashlib.sha256(path.read_bytes()).hexdigest() == digest
        ):
            continue
        temp = dest / (name + ".partial")
        run(
            [
                "/usr/bin/scp",
                "-q",
                "-o",
                "BatchMode=yes",
                "root@137.184.211.55:" + REMOTE + "/" + name,
                str(temp),
            ]
        )
        if hashlib.sha256(temp.read_bytes()).hexdigest() != digest:
            temp.unlink()
            raise ValueError("media_hash_mismatch")
        temp.chmod(0o600)
        temp.replace(path)
        copied += 1
    report = {
        "healthy": True,
        "checked_at": time.time(),
        "copied": copied,
        "source": data["status"],
    }
    temp = dest / "status.new"
    temp.write_text(json.dumps(report))
    temp.replace(dest / "status.json")
    return report


if __name__ == "__main__":
    try:
        print(json.dumps(pull()))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        print(json.dumps({"healthy": False, "reason": "media_offsite_copy_failed"}))
        raise SystemExit(1) from None
