"""Rehearse the Kit 1.0.0 upgrade and rollback on Linux with CPython 3.12.

Run python3.12 -I scripts/check_kit_transition.py WHEELHOUSE in a full checkout.
The candidate is the committed HEAD, excluding any uncommitted changes.
Prepare the wheelhouse beforehand. All pip operations here use
local files, and both installs use one disposable, initially empty environment.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PINS = ROOT / "docs/ops/pins"
KIT = "releases/rationyx-mcp-v1.0.0"
KIT_TREE = "9b62269e84ba520fd7d04e93f175854219866186"
PINS_TREE = "caa2b7eee00c412093180781b734a7850965c6b2"
CANDIDATE = ROOT / "releases/rationyx-mcp-v1.1.0/kit"
BASE = "f07ce42186af239741b5aeae2668fb85813479ce"
BASE_HASH = "dbc1185b8ea5b2103c474454b6ab0d6bd0c4f6813bda84dd996a71cd74bf4878"


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def build_pair(tmp, env, run, builder):
    def git(*args, cwd=ROOT):
        # Use the same clean environment for the checkout and extracted source.
        return run(
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            f"core.attributesFile={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-C",
            cwd,
            *args,
        )

    check(git("rev-parse", f"HEAD:{KIT}") == KIT_TREE, "Kit 1.0.0 tree changed")
    check(
        git("rev-parse", "HEAD:docs/ops/pins") == PINS_TREE, "Kit 1.0.0 locks changed"
    )
    git(
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--exit-code",
        "HEAD",
        "--",
        KIT,
        "docs/ops/pins",
    )

    def build(label, revision):
        env["SOURCE_DATE_EPOCH"] = git("show", "-s", "--format=%ct", revision)
        archive = tmp / (label + ".zip")
        git("archive", "--format=zip", "-o", archive, revision)
        src = tmp / label
        with zipfile.ZipFile(archive) as source:
            source.extractall(src)
        if label == "candidate":
            # Use exactly the same base + delta and reproducible timestamp as pilot.py.
            git(
                "apply",
                "--no-index",
                "--whitespace=error",
                CANDIDATE / "application.patch",
                cwd=src,
            )
            env["SOURCE_DATE_EPOCH"] = "1797097306"
        dist = tmp / (label + "-dist")
        run(
            builder,
            "-I",
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--no-index",
            "--no-build-isolation",
            "-w",
            dist,
            src,
        )
        (wheel,) = dist.glob("*.whl")
        return wheel

    old = build("old", BASE)
    check(
        hashlib.sha256(old.read_bytes()).hexdigest() == BASE_HASH,
        "The baseline wheel must match the signed Kit 1.0.0 manifest",
    )
    current = build("current", "HEAD")
    version = tomllib.loads((tmp / "current/pyproject.toml").read_text())["project"][
        "version"
    ]
    newer = run(
        builder,
        "-I",
        "-c",
        "import sys\nfrom packaging.version import Version\n"
        "print(Version(sys.argv[1]) > Version('3.13.5'))",
        version,
    )
    check(newer == "True", "The application must be newer than Kit 1.0.0's 3.13.5")
    print(f"PASS reproduced {old.name} and built {current.name}", flush=True)
    candidate = build("candidate", "f4d306e2bdb03116d98d5dd4f70b1fb035aaceda")
    return old, current, version, candidate


def transition(tmp, run, python, old, current, version, candidate):
    database = tmp / "demo.db"
    backups = tmp / "generations"
    cli = [python, "-I", "-m", "tools.memory_backup"]

    def install(wheel, expected, gzip_cli, lock=None):
        target = (
            [wheel]
            if lock is None
            else [
                "--require-hashes",
                "--only-binary=:all:",
                "--find-links",
                wheel.parent,
                "-r",
                lock,
            ]
        )
        run(
            python,
            "-I",
            "-m",
            "pip",
            "install",
            "--no-deps",
            "--no-index",
            "--upgrade",
            *target,
        )
        run(python, "-I", "-m", "pip", "check")
        state = run(
            python,
            "-I",
            "-c",
            "import importlib.metadata as m, importlib.util as u, db_utils as db\n"
            "print(m.version('sqlite-memory-mcp'), "
            "u.find_spec('tools.memory_backup') is not None, hasattr(db, 'restore_backup'))",
        )
        check(
            state == f"{expected} {gzip_cli} {gzip_cli}",
            f"Wrong installed build: {state}",
        )
        print(f"PASS installed {expected}, gzip CLI = {gzip_cli}", flush=True)

    def demo(db):
        return json.loads(
            run(python.parent / "sqlite-memory-demo", "--db", db, "--json")
        )

    def check_rows(db, expected):
        with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
            ids = {row[0] for row in conn.execute("SELECT id FROM tasks")}
            check(ids == expected, "Recovered task or note IDs differ")
            check(
                conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
                "Integrity failed",
            )
            check(
                not conn.execute("PRAGMA foreign_key_check").fetchall(),
                "Broken references",
            )

    install(old, "3.13.5", False, PINS / "application.lock")
    first = demo(database)
    ids = {first["task_id"], first["note_id"]}
    legacy = run(
        python,
        "-I",
        "-c",
        "import db_utils,sys\n"
        "print(db_utils.create_backup(sys.argv[1],backup_dir=sys.argv[2])['path'])",
        database,
        backups,
    )
    install(candidate, "3.14.0", True, CANDIDATE / "locks/application.lock")
    compressed = json.loads(run(*cli, "create", database, backups))["path"]
    plain = json.loads(run(*cli, "create", database, backups, "--no-gzip"))["path"]
    rollback_db = tmp / "from-gzip.db"
    for folder, fmt in ((legacy, 1), (plain, 1), (compressed, 2)):
        manifest = json.loads((Path(folder) / "manifest.json").read_text())
        payload = "memory.db.gz" if fmt == 2 else "memory.db"
        check(
            (manifest["manifest_version"], manifest["backup_file"]) == (fmt, payload),
            "Unexpected backup format",
        )
        check(json.loads(run(*cli, "verify", folder))["ok"], "Verification failed")
        restored = rollback_db if fmt == 2 else tmp / (Path(folder).name + ".db")
        check(
            json.loads(run(*cli, "restore", folder, restored))["ok"], "Restore failed"
        )
        check_rows(restored, ids)

    # Reinstall the exact pinned wheel. The old app can use the restored DB,
    # but must never receive the gzip payload itself as an SQLite file.
    install(old, "3.13.5", False, PINS / "application.lock")
    second = demo(rollback_db)
    ids.update((second["task_id"], second["note_id"]))
    check(len(ids) == 4, "Expected two original rows and two rollback writes")
    check_rows(rollback_db, ids)
    # Also exercise a later checkout without confusing its wheel with the frozen kit.
    install(current, version, True)
    check(
        json.loads(run(*cli, "verify", compressed))["ok"],
        "HEAD cannot verify Kit 1.1.0 v2",
    )
    check_rows(rollback_db, ids)
    print(
        "PASS restored both v1 generations and default gzip v2, then wrote with Kit 1.0.0"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheelhouse", type=Path)
    args = parser.parse_args()
    check(sys.version_info[:2] == (3, 12), "Use CPython 3.12 for the locked wheels")
    os.umask(0o022)
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        env = dict(
            PATH=os.environ["PATH"],
            HOME=name,
            TMPDIR=name,
            LC_ALL="C.UTF-8",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_TERMINAL_PROMPT="0",
            SQLITE_MEMORY_DB=str(tmp / "demo.db"),
            SQLITE_MEMORY_LOG_DIR=str(tmp / "logs"),
            PIP_CONFIG_FILE=os.devnull,
            PIP_DISABLE_PIP_VERSION_CHECK="1",
            PIP_NO_CACHE_DIR="1",
            PIP_NO_INDEX="1",
            TZ="UTC",
        )

        def run(*cmd):
            return subprocess.check_output(
                cmd, cwd=tmp, env=env, text=True, timeout=180
            ).strip()

        def venv(label, *groups):
            location = tmp / label
            run(sys.executable, "-I", "-m", "venv", location)
            python = location / "bin/python"
            requirements = [
                arg for group in groups for arg in ("-r", PINS / f"{group}.lock")
            ]
            run(
                python,
                "-I",
                "-m",
                "pip",
                "install",
                "--no-index",
                "--only-binary=:all:",
                "--no-deps",
                "--require-hashes",
                "--find-links",
                args.wheelhouse.resolve(),
                *requirements,
            )
            return python

        pair = build_pair(tmp, env, run, venv("builder", "build"))
        transition(tmp, run, venv("client", "bootstrap", "runtime"), *pair)


if __name__ == "__main__":
    main()
