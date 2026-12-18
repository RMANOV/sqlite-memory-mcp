"""Create, inspect and restore local SQLite backup generations."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import db_utils


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser(
        "create", allow_abbrev=False, help="Take a consistent SQLite snapshot"
    )
    create.add_argument("database", type=Path)
    create.add_argument("directory", type=Path, help="Dedicated backup root")
    compression = create.add_mutually_exclusive_group()
    compression.add_argument(
        "--gzip", action="store_const", const=True, help="Store memory.db.gz (default)"
    )
    compression.add_argument(
        "--no-gzip",
        action="store_const",
        dest="gzip",
        const=False,
        help="Store a plain memory.db for v1 readers",
    )
    create.add_argument(
        "--keep",
        type=int,
        help="Keep the newest N generations across both formats (default: keep all)",
    )
    actions.add_parser("list").add_argument("directory", type=Path)
    actions.add_parser("verify").add_argument("generation", type=Path)
    restore = actions.add_parser("restore", help="Restore into a new file only")
    restore.add_argument("generation", type=Path)
    restore.add_argument("destination", type=Path)

    args = parser.parse_args(argv)
    try:
        if args.action == "create":
            # Never prune a previously retained generation on an implicit CLI default.
            keep = args.keep
            if keep is None:
                keep = sys.maxsize
            result = db_utils.create_backup(
                str(args.database),
                backup_dir=str(args.directory),
                compress=args.gzip is not False,
                generations=keep,
            )
        elif args.action == "list":
            result = db_utils.list_backups(str(args.directory))
        elif args.action == "verify":
            result = db_utils.verify_backup(str(args.generation))
        else:
            result = db_utils.restore_backup(
                str(args.generation), str(args.destination)
            )
        print(json.dumps(result, indent=2))
        return 1 if isinstance(result, dict) and result.get("ok") is False else 0
    except (db_utils.BackupError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"Backup {args.action} failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
