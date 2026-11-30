#!/usr/bin/env python3
"""Name a catena-ce tree by the hash of what a catena-admin image ships of it.

A catena-admin image carries the catena-ce tree it was built with, and records
that tree's hash in VENDOR.json beside it. catena-admin
scripts/vendor-catena-ce.sh copies the files this module lists and records the
hash this module computes, and reconcile/roles/payload compares the tree
running a converge with the record of the image its engines come from. One
implementation on both sides, so the two cannot disagree about what a tree is.

What ships: the files git tracks under ansible/, minus ansible/tests/ and any
the working tree has deleted, with their bytes on disk. The hash is the sha256
of one line per file, sorted by path: `<path>\\0<sha256 of its content>\\n`,
the path relative to the tree root.

A tree with no git checkout is one staged out of an image (catena-admin
catena-converge): it carries the image's VENDOR.json beside ansible/, and its
hash is the one recorded there.

`--verify` checks a staged tree against that record: it hashes every regular
file under <root>/ansible with the same line format, so a byte changed,
added or removed since the image was extracted fails, and it refuses any entry
that is not a file or directory, not owned by the user running it (root in a
converge), or writable by group or other. With `--private` the root directory
must also be closed to group and other, as the converge's stage is. Two things
are not part of the hash: ansible/inventory/onbox, which the converge writes
into the stage for the run, and __pycache__ directories, which Python writes
on import (their entries still pass the owner and mode checks). A git checkout
has no record to verify against and is named as `identify` names it.

Usage:
  tree_hash.py <tree root>            {"tree_sha256": ..., "describe": ...}
  tree_hash.py --sha256 <tree root>   the hash alone
  tree_hash.py --files <tree root>    the shipped paths, NUL-separated
  tree_hash.py --verify [--private] <tree root>
                                      the first form, after the checks above
  tree_hash.py --roles <tree root>    {"<reconcile role>": <hash of its files>}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

SHIPPED = "ansible"
NOT_SHIPPED = "ansible/tests/"
RECORD = "VENDOR.json"
NOT_HASHED = ("ansible/inventory/onbox",)
BYTECODE_DIR = "__pycache__"
ROLES_DIR = "ansible/reconcile/roles"


def shipped_files(root: Path) -> list[str]:
    """The paths an image ships of the checkout at root, sorted."""
    out = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", SHIPPED],
        check=True, capture_output=True).stdout.decode("utf-8")
    return sorted(p for p in out.split("\0")
                  if p and not p.startswith(NOT_SHIPPED)
                  and (root / p).exists())


def content_hash(root: Path, paths: list[str]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(paths):
        file_sha = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        digest.update(f"{rel}\0{file_sha}\n".encode("utf-8"))
    return digest.hexdigest()


def _describe(root: Path) -> str:
    r = subprocess.run(
        ["git", "-C", str(root), "describe", "--always", "--dirty", "--tags"],
        capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else ""


def identify(root: Path) -> dict[str, str]:
    """The tree's hash and version: computed for a git checkout, read from
    VENDOR.json for a tree staged out of an image."""
    if (root / ".git").exists():
        return {"tree_sha256": content_hash(root, shipped_files(root)),
                "describe": _describe(root)}
    record = json.loads((root / RECORD).read_text(encoding="utf-8"))
    return {"tree_sha256": str(record.get("tree_sha256") or ""),
            "describe": str(record.get("describe") or "")}


def _staged_files(root: Path, owner: int, private: bool) -> list[str]:
    """The files of a staged tree that count toward its hash, checking every
    entry's type, owner and mode on the way."""
    rootstat = root.lstat()
    if not stat.S_ISDIR(rootstat.st_mode) or rootstat.st_uid != owner:
        raise ValueError(f"{root} is not a directory owned by the stage's owner")
    if private and rootstat.st_mode & 0o077:
        raise ValueError(f"{root} is open to group or other")
    paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root / SHIPPED):
        for name in dirnames + filenames:
            full = Path(dirpath) / name
            st = full.lstat()
            rel = full.relative_to(root).as_posix()
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                raise ValueError(f"{rel} is neither a file nor a directory")
            if st.st_uid != owner:
                raise ValueError(f"{rel} is not owned by the stage's owner")
            if st.st_mode & 0o022:
                raise ValueError(f"{rel} is writable by group or other")
            if stat.S_ISREG(st.st_mode) and not not_hashed(rel):
                paths.append(rel)
    return sorted(paths)


def not_hashed(rel: str) -> bool:
    """Whether the path (relative to the tree root) stays out of the hash."""
    return (any(rel == p or rel.startswith(p + "/") for p in NOT_HASHED)
            or f"/{BYTECODE_DIR}/" in rel)


def verify(root: Path, owner: int | None = None, private: bool = False) -> dict[str, str]:
    """identify(root), after proving a staged tree is the tree its record
    names. The owner is the user running this, root in a converge. Raises
    ValueError when it is not."""
    named = identify(root)
    if (root / ".git").exists():
        return named
    found = content_hash(root, _staged_files(
        root, os.geteuid() if owner is None else owner, private))
    if found != named["tree_sha256"]:
        raise ValueError(
            f"its files hash to {found}, not the recorded {named['tree_sha256'] or '(none)'}")
    return named


def role_hashes(root: Path) -> dict[str, str]:
    """One input hash per reconcile role: the hash of the files under the
    role's directory, in the line format of the tree hash."""
    if (root / ".git").exists():
        files = shipped_files(root)
    else:
        files = sorted(p.relative_to(root).as_posix()
                       for p in (root / SHIPPED).rglob("*")
                       if p.is_file() and not not_hashed(p.relative_to(root).as_posix()))
    out: dict[str, list[str]] = {}
    for rel in files:
        parts = rel.split("/")
        if len(parts) > 4 and rel.startswith(ROLES_DIR + "/") and not not_hashed(rel):
            out.setdefault(parts[3], []).append(rel)
    return {role: content_hash(root, paths) for role, paths in sorted(out.items())}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--sha256", action="store_true")
    mode.add_argument("--files", action="store_true")
    mode.add_argument("--roles", action="store_true")
    mode.add_argument("--verify", action="store_true")
    ap.add_argument("--private", action="store_true",
                    help="with --verify: the root directory must be 0700")
    ap.add_argument("root", type=Path)
    args = ap.parse_args(argv)
    if args.private and not args.verify:
        ap.error("--private goes with --verify")
    try:
        if args.verify:
            print(json.dumps(verify(args.root, private=args.private)))
        elif args.roles:
            print(json.dumps(role_hashes(args.root)))
        elif args.files:
            sys.stdout.write("".join(p + "\0" for p in shipped_files(args.root)))
        elif args.sha256:
            print(identify(args.root)["tree_sha256"])
        else:
            print(json.dumps(identify(args.root)))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"tree_hash: cannot {'verify' if args.verify else 'name'} the tree at {args.root}: {exc}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
