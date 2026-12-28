#!/usr/bin/env python3
"""Patch the canvas platform gate and refresh desktop-entry content digests."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

CHUNK_REL = "public/_next/static/chunks/1sf5mlg78pwma.js"
CHUNK_PATH = "/_next/static/chunks/1sf5mlg78pwma.js"
OLD = b':n_.includes(t)?{kind:"supported"}'
NEW = b':nM.includes(t)?{kind:"supported"}'


def atomic_write(path: Path, data: bytes) -> None:
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main() -> None:
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--app", help="LibTV app bundle path")
    source.add_argument("--web-root", help="Contents/Resources/web/app path")
    args = parser.parse_args()

    root = Path(args.web_root) if args.web_root else Path(args.app) / "Contents/Resources/web/app"
    chunk = root / CHUNK_REL
    manifest_path = root / "desktop-entry.json"
    digest_path = root / "desktop-entry.sha256"

    data = chunk.read_bytes()
    old_count = data.count(OLD)
    new_count = data.count(NEW)
    if old_count == 1 and new_count == 0:
        assert len(OLD) == len(NEW)
        data = data.replace(OLD, NEW)
        atomic_write(chunk, data)
        print("OK   canvas darwin platform gate")
    elif old_count == 0 and new_count == 1:
        print("OK   canvas darwin platform gate (already patched)")
    else:
        raise SystemExit(f"FAIL canvas platform gate: old={old_count} new={new_count}")

    actual_sha = hashlib.sha256(data).hexdigest()
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    entry = next(f for f in manifest["files"] if f["path"] == CHUNK_PATH)
    if entry["size"] != len(data):
        raise SystemExit(f"FAIL chunk size changed: manifest={entry['size']} actual={len(data)}")

    if entry["sha256"] != actual_sha:
        old_sha = entry["sha256"].encode()
        if raw.count(old_sha) != 1:
            raise SystemExit("FAIL manifest chunk digest anchor is not unique")
        raw = raw.replace(old_sha, actual_sha.encode())
        json.loads(raw)
        atomic_write(manifest_path, raw)
        print("OK   desktop-entry.json chunk sha256")
    else:
        print("OK   desktop-entry.json chunk sha256 (already current)")

    manifest_sha = hashlib.sha256(raw).hexdigest()
    recorded = digest_path.read_text().split()[0]
    if recorded != manifest_sha:
        atomic_write(digest_path, (manifest_sha + "\n").encode())
        print("OK   desktop-entry.sha256 root digest")
    else:
        print("OK   desktop-entry.sha256 root digest (already current)")


if __name__ == "__main__":
    main()
