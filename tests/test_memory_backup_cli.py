"""Run the operator commands on a new database and directory per case."""

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


def cli(*args, expected=0):
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "tools.memory_backup", *map(str, args)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == expected, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout) if proc.stdout else None


@pytest.mark.parametrize(
    ("flags", "filename", "version"),
    [
        ([], "memory.db.gz", 2),
        (["--gzip"], "memory.db.gz", 2),
        (["--no-gzip"], "memory.db", 1),
    ],
)
def test_explicit_paths_create_verify_recover(tmp_path, flags, filename, version):
    source = tmp_path / "input.db"
    root = tmp_path / "backup root"
    dest = tmp_path / "output.db"
    with sqlite3.connect(source) as db:
        db.execute("create table catalog(title text)")
        db.execute("insert into catalog values ('София')")
    db.close()
    info = cli("create", source, root, *flags)
    assert info["manifest_version"] == version
    assert info["backup_file"] == filename
    assert {p.name for p in Path(info["path"]).iterdir()} == {filename, "manifest.json"}
    assert cli("list", root) == [info["path"]]
    assert cli("verify", info["path"])["ok"]
    cli("restore", info["path"], dest)
    with sqlite3.connect(dest) as db:
        assert db.execute("select * from catalog").fetchall() == [("София",)]
    db.close()
    before = dest.read_bytes()
    cli("restore", info["path"], dest, expected=1)
    assert dest.read_bytes() == before


def test_cli_rotates_only_on_request(tmp_path, monkeypatch):
    monkeypatch.setenv("SQLITE_MEMORY_BACKUP_GENERATIONS", "1")
    source = tmp_path / "original.db"
    with sqlite3.connect(source) as db:
        db.execute("create table demo(k integer)")
    db.close()
    root = tmp_path / "backups"
    old = cli("create", source, root, "--no-gzip")
    new = cli("create", source, root)
    assert (old["manifest_version"], new["manifest_version"]) == (1, 2)
    assert set(cli("list", root)) == {old["path"], new["path"]}
    last = cli("create", source, root, "--keep", "1")
    assert cli("list", root) == [last["path"]]
    cli("create", source, root, "--keep", "0", expected=1)
    assert cli("list", root) == [last["path"]]
    cli("create", tmp_path / "absent", root, expected=1)
    assert not (tmp_path / "absent").exists()


def test_conflicting_compression_flags_rejected_before_backup(tmp_path):
    root = tmp_path / "backups"
    cli("create", tmp_path / "not-used.db", root, "--gzip", "--no-gzip", expected=2)
    assert not root.exists()


def test_no_accidental_rotation_from_abbreviated_flag(tmp_path):
    root = tmp_path / "backups"
    cli("create", tmp_path / "not-used.db", root, "--ke", "1", expected=2)
    assert not root.exists()


def test_restore_or_verify_corrupt_archive_fails_loudly(tmp_path):
    source = tmp_path / "input.db"
    with sqlite3.connect(source) as db:
        db.execute("create table catalog(title text)")
    db.close()
    info = cli("create", source, tmp_path / "root", "--gzip")
    archive = Path(info["path"]) / "memory.db.gz"
    archive.write_bytes(archive.read_bytes()[:-10])
    cli("verify", info["path"], expected=1)
    target = tmp_path / "recovered.db"
    cli("restore", info["path"], target, expected=1)
    assert not target.exists()
