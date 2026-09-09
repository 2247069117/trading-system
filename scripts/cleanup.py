#!/usr/bin/env python3
"""One-off repository hygiene for issue #16.

Prunes untracked agent scratch files and archives leftover mailbox files that
were already ingested into SQLite. Dry-run by default: nothing is deleted or
moved until `--apply` is passed.
"""
import argparse
import json
from pathlib import Path

from common import ROOT, Store
from supervisor import archive_inbox

SKIP_DIRECTORIES = {".git", ".venv", "__pycache__", "node_modules", "archive", ".mypy_cache", ".pytest_cache"}
MAILBOXES = ("proposals", "verdicts")


def is_scratch(relative, name):
    if name.startswith("tmp_"):
        return True
    if name.startswith(".") and name.endswith(".py"):
        return True
    if ".bak" in name:
        return True
    parts = relative.parts
    if parts[:1] == ("state",) and name.startswith("tmp"):
        return True
    return parts[:2] == ("state", "tmp")


def scratch_files(root):
    root = Path(root)
    found = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if SKIP_DIRECTORIES & set(relative.parts):
            continue
        if is_scratch(relative, path.name):
            found.append(path)
    return found


def inbox_backlog(store, root):
    """Mailbox files whose ingest marker already exists and can be archived."""
    ready, kept = [], []
    for folder in MAILBOXES:
        for path in sorted((Path(root) / folder).glob("*.json")):
            if store.get("inbox", folder + "/" + path.name):
                ready.append((path, folder))
            else:
                kept.append(str(path.relative_to(root)))
    return ready, kept


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true",
                        help="delete scratch files and archive ingested mailbox files")
    args = parser.parse_args()
    root = Path(ROOT)
    scratch = scratch_files(root)
    store = Store(root)
    try:
        ready, kept = inbox_backlog(store, root)
    finally:
        store.close()
    archived = []
    if args.apply:
        for path, folder in ready:
            archived.append(archive_inbox(root, path, folder))
    report = {"root": str(root), "applied": bool(args.apply),
              "scratch_files": [str(path.relative_to(root)) for path in scratch],
              "scratch_count": len(scratch),
              "archivable_inbox": [str(path.relative_to(root)) for path, _ in ready],
              "inbox_without_marker": kept,
              "archived": archived,
              "note": "dry run; pass --apply to delete scratch files and archive ingested inbox files"}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
