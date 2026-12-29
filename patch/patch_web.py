#!/usr/bin/env python3
"""Patch the canvas platform gate and refresh desktop-entry content digests."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile

WEB_PATCHES = [
    {
        "version": "1.1.22",
        "rel": "public/_next/static/chunks/04iqa5bi2cc_m.js",
        "path": "/_next/static/chunks/04iqa5bi2cc_m.js",
        # 1.1.22 的 nM 仅含 win32；darwin/win32 列表改名为 nP。
        "old": b':nM.includes(t)?{kind:"supported"}',
        "new": b':nP.includes(t)?{kind:"supported"}',
    },
    {
        "version": "1.1.21",
        "rel": "public/_next/static/chunks/1sf5mlg78pwma.js",
        "path": "/_next/static/chunks/1sf5mlg78pwma.js",
        "old": b':n_.includes(t)?{kind:"supported"}',
        "new": b':nM.includes(t)?{kind:"supported"}',
    },
]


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
    manifest_path = root / "desktop-entry.json"
    digest_path = root / "desktop-entry.sha256"

    found = []
    for spec in WEB_PATCHES:
        chunk = root / spec["rel"]
        if chunk.is_file():
            data = chunk.read_bytes()
            found.append((spec, chunk, data))
    if not found:
        raise SystemExit("FAIL canvas platform gate: 未找到 1.1.21/1.1.22 chunk")

    selected = None
    for item in found:
        spec, _chunk, data = item
        if data.count(spec["old"]) == 1 or data.count(spec["new"]) == 1:
            selected = item
            break
    if selected is None:
        selected = found[0]
    spec, chunk, data = selected
    old_count = data.count(spec["old"])
    new_count = data.count(spec["new"])
    if old_count == 1 and new_count == 0:
        assert len(spec["old"]) == len(spec["new"])
        data = data.replace(spec["old"], spec["new"])
        atomic_write(chunk, data)
        print(f"OK   canvas darwin platform gate ({spec['version']})")
    elif old_count == 0 and new_count == 1:
        print(f"OK   canvas darwin platform gate ({spec['version']}, already patched)")
    else:
        raise SystemExit(f"FAIL canvas platform gate ({spec['version']}): "
                         f"old={old_count} new={new_count}")

    actual_sha = hashlib.sha256(data).hexdigest()
    raw = manifest_path.read_bytes()
    manifest = json.loads(raw)
    entry = next(f for f in manifest["files"] if f["path"] == spec["path"])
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
