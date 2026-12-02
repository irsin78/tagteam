"""Read or explicitly edit the local, shared tagteam preference file."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

LIMIT = 2048
MISSING_REVISION = "missing"


class MemoryStoreError(ValueError):
    """The memory or draft cannot be used."""


def memory_path():
    home = Path(os.environ.get("TAGTEAM_HOME") or Path.home() / ".tagteam")
    return home.absolute() / "memory.md"


def decode(raw):
    if len(raw) > LIMIT:
        raise MemoryStoreError("memory exceeds the %d-byte UTF-8 limit" % LIMIT)
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MemoryStoreError("memory must be valid UTF-8") from exc
    if any((ord(char) < 32 and char not in "\t\r\n") or 127 <= ord(char) <= 159 for char in value):
        raise MemoryStoreError("memory contains unsupported control characters")
    return value


def read_file(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise MemoryStoreError("%s must be a regular file" % path)
    with path.open("rb") as stream:
        return stream.read(LIMIT + 1)


def snapshot(path):
    try:
        raw = read_file(path)
    except FileNotFoundError:
        return MISSING_REVISION, ""
    try:
        text = decode(raw)
    except MemoryStoreError as exc:
        raise MemoryStoreError("%s: %s" % (path, exc)) from exc
    return hashlib.sha256(raw).hexdigest(), text


def read_memory():
    """Return the stored text, or an empty string when memory.md is absent."""
    return snapshot(memory_path())[1]


def atomic_replace(path, raw):
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=".memory-", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def edit(path, expected, raw):
    # Reuse the portable lock for machine-local state. Readers see either complete revision.
    from models_collect import machine_lock

    with machine_lock(path.parent, "memory.lock", wait=2) as held:
        if not held:
            raise MemoryStoreError("could not lock %s; try again" % path)
        actual, _ = snapshot(path)
        if actual != expected:
            raise MemoryStoreError("memory revision changed; run show and review the current rules before retrying")
        if raw is None:
            if actual != MISSING_REVISION:
                path.unlink()
            return MISSING_REVISION
        revision = hashlib.sha256(raw).hexdigest()
        if revision != actual:
            atomic_replace(path, raw)
        return revision


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="print the current revision and text as JSON")
    replace = commands.add_parser("replace", help="save the complete rules from stdin or a UTF-8 draft file")
    replace.add_argument("--if-revision", required=True)
    replace.add_argument("--file", type=Path)
    clear = commands.add_parser("clear", help="delete the memory file if its revision matches")
    clear.add_argument("--if-revision", required=True)
    args = parser.parse_args(argv)
    path = memory_path()
    try:
        if args.command == "show":
            revision, value = snapshot(path)
            result = {"revision": revision, "text": value}
        else:
            if os.environ.get("HARNESS_DELEGATE_RUN") == "1":
                raise MemoryStoreError("worker runs cannot change common memory")
            raw = None
            if args.command == "replace":
                raw = read_file(args.file) if args.file else sys.stdin.buffer.read(LIMIT + 1)
                decode(raw)
            result = {"revision": edit(path, args.if_revision, raw)}
    except (MemoryStoreError, OSError) as exc:
        print("common_memory.py: %s" % exc, file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
