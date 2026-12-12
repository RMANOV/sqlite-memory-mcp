"""Public backup/restore contract on synthetic SQLite generations only."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sqlite3
import stat

import pytest

import db_utils as db


START = datetime(2026, 12, 12, tzinfo=timezone.utc)


@pytest.fixture
def catalog(tmp_path):
    path = tmp_path / "source.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT)")
        conn.executemany(
            "INSERT INTO books(title) VALUES (?)", [("Library volume",)] * 300
        )
        conn.commit()
    return path


def generation(catalog, tmp_path, *, day=0, keep=10, **kwargs):
    return db.create_backup(
        str(catalog),
        backup_dir=str(tmp_path / "backups"),
        now=START + timedelta(days=day),
        generations=keep,
        **kwargs,
    )


def titles(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT title FROM books ORDER BY id").fetchall()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_manifest(directory):
    return json.loads((directory / "manifest.json").read_text(encoding="utf-8"))


def write_manifest(directory, manifest):
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_compact_generation_includes_committed_wal_and_omits_pending_row(
    tmp_path, catalog
):
    with closing(sqlite3.connect(catalog)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        main_before = catalog.read_bytes()
        writer.execute("INSERT INTO books(title) VALUES ('Committed edition')")
        writer.commit()
        wal = Path(str(catalog) + "-wal")
        wal_before = wal.read_bytes()
        assert wal_before and catalog.read_bytes() == main_before
        writer.execute("INSERT INTO books(title) VALUES ('Uncommitted draft')")

        raw = generation(catalog, tmp_path, compress=False)
        packed = generation(catalog, tmp_path)
        assert catalog.read_bytes() == main_before and wal.read_bytes() == wal_before

    directory = Path(packed["path"])
    archive = directory / "memory.db.gz"
    assert set(p.name for p in directory.iterdir()) == {archive.name, "manifest.json"}
    manifest = read_manifest(directory)
    compressed = archive.read_bytes()
    plain = gzip.decompress(compressed)
    assert plain == Path(raw["backup_path"]).read_bytes()
    assert manifest["format"] == "gzip"
    assert manifest["manifest_version"] == db.BACKUP_MANIFEST_VERSION == 2
    assert (
        manifest["compression_level"] == 6 and manifest["backup_file"] == archive.name
    )
    assert (manifest["backup_bytes"], manifest["sha256"]) == (
        len(compressed),
        digest(compressed),
    )
    assert (manifest["snapshot_bytes"], manifest["snapshot_sha256"]) == (
        len(plain),
        digest(plain),
    )
    assert len(compressed) < len(plain)
    assert Path(packed["backup_path"]) == archive
    report = db.verify_backup(str(directory))
    assert report["ok"] and report["quick_check"] == ["ok"]
    assert report["row_counts"]["books"] == 301

    restored = tmp_path / "restored.db"
    result = db.restore_backup(str(directory), str(restored))
    assert result["ok"] and result["sha256"] == digest(plain)
    assert result["bytes"] == len(plain) and restored.read_bytes() == plain
    assert titles(restored) == [("Library volume",)] * 300 + [("Committed edition",)]
    if os.name == "posix":
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        for path in (archive, directory / "manifest.json", restored):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("record_checksum", [True, False])
def test_restore_preexisting_v1_manifest(tmp_path, catalog, record_checksum):
    # The source tree used to support both settings. A v1 fixture produced
    # here does not depend on the new writer getting the legacy format right.
    directory = tmp_path / "backups" / "20261201T000000Z"
    directory.mkdir(parents=True)
    data = catalog.read_bytes()
    (directory / "memory.db").write_bytes(data)
    manifest = {
        "manifest_version": 1,
        "generation": directory.name,
        "backup_file": "memory.db",
        "backup_bytes": len(data),
        "sha256": digest(data) if record_checksum else None,
        "schema_objects": 1,
        "row_counts": {"books": 300},
    }
    write_manifest(directory, manifest)
    assert str(directory) in db.list_backups(str(directory.parent))
    assert db.verify_backup(str(directory))["ok"]
    dest = tmp_path / "v1-restored.db"
    result = db.restore_backup(str(directory), str(dest))
    assert result["manifest_checksum_verified"] is record_checksum
    assert result["sha256"] == digest(data)
    assert dest.read_bytes() == data


@pytest.mark.parametrize("compress", [False, True])
def test_restore_generation_created_without_row_inventory(tmp_path, catalog, compress):
    run = generation(catalog, tmp_path, compress=compress, row_counts=False)
    assert run["row_counts"] == {}
    dest = tmp_path / "limited-inventory.db"
    db.restore_backup(run["path"], str(dest))
    assert titles(dest) == titles(catalog)


def test_compact_checksum_cannot_be_disabled(tmp_path, catalog):
    result = generation(catalog, tmp_path, checksum=False)
    packed = Path(result["backup_path"]).read_bytes()
    assert result["sha256"] == digest(packed)
    assert result["snapshot_sha256"] == digest(gzip.decompress(packed))


@pytest.mark.parametrize(
    "fault",
    [
        "truncated",
        "crc",
        "backup_bytes",
        "sha256",
        "snapshot_bytes",
        "snapshot_sha256",
        "schema_objects",
        "row_counts",
        "invalid-sqlite-image",
    ],
)
def test_bad_generation_never_becomes_a_restored_database(tmp_path, catalog, fault):
    old = generation(catalog, tmp_path, compress=False)
    packed = generation(catalog, tmp_path)
    directory = Path(packed["path"])
    archive = Path(packed["backup_path"])
    manifest = read_manifest(directory)
    if fault == "truncated":
        archive.write_bytes(archive.read_bytes()[:-5])
    elif fault == "crc":
        # Preserve the outer digest to exercise gzip's own integrity check.
        broken = bytearray(archive.read_bytes())
        broken[-8] ^= 1
        archive.write_bytes(broken)
        manifest["sha256"] = digest(broken)
    elif fault == "invalid-sqlite-image":
        # Transport and content hashes agree. The SQLite verifier still has
        # to reject a file containing an ordinary text document.
        plain = b"library catalogue as text, instead of a SQLite database"
        packed_text = gzip.compress(plain, compresslevel=6)
        archive.write_bytes(packed_text)
        manifest.update(
            backup_bytes=len(packed_text),
            sha256=digest(packed_text),
            snapshot_bytes=len(plain),
            snapshot_sha256=digest(plain),
        )
    elif fault in ("sha256", "snapshot_sha256"):
        manifest[fault] = "0" * 64
    elif fault == "row_counts":
        manifest["row_counts"]["books"] += 1
    else:
        manifest[fault] += 1
    write_manifest(directory, manifest)

    assert db.verify_backup(str(directory))["ok"] is False
    dest = tmp_path / "restore" / "books.db"
    dest.parent.mkdir()
    with pytest.raises(db.BackupError):
        db.restore_backup(str(directory), str(dest))
    assert list(dest.parent.iterdir()) == []
    db.restore_backup(old["path"], str(dest))
    assert titles(dest) == titles(catalog)


def test_changed_gzip_content_is_rejected_before_publication(
    tmp_path, catalog, monkeypatch
):
    good = generation(catalog, tmp_path, compress=False, keep=1)
    original_write = gzip.GzipFile.write
    injected = []

    def store_different_bytes(stream, data):
        if data and not injected:
            injected.append(True)
            changed = bytearray(data)
            changed[-1] ^= 1
            return original_write(stream, changed)
        return original_write(stream, data)

    with monkeypatch.context() as patch:
        patch.setattr(gzip.GzipFile, "write", store_different_bytes)
        with pytest.raises(db.BackupError):
            generation(catalog, tmp_path, compress=True, keep=1, day=1)
    assert injected
    assert db.list_backups(str(tmp_path / "backups")) == [good["path"]]
    dest = tmp_path / "last-good.db"
    db.restore_backup(good["path"], str(dest))
    assert titles(dest) == titles(catalog)


def test_mixed_generations_share_rotation_without_touching_foreign_directory(
    tmp_path, catalog
):
    root = tmp_path / "backups"
    unrelated = root / "operator-notes"
    unrelated.mkdir(parents=True)
    marker = unrelated / "note"
    marker.write_bytes(b"keep")
    runs = [
        generation(catalog, tmp_path, compress=bool(i % 2), day=i, keep=2)
        for i in range(4)
    ]
    assert db.list_backups(str(root)) == [runs[2]["path"], runs[3]["path"]]
    assert all(not Path(run["path"]).exists() for run in runs[:2])
    for i, run in enumerate(runs[2:]):
        dest = tmp_path / f"restored-{i}.db"
        db.restore_backup(run["path"], str(dest))
        assert titles(dest) == titles(catalog)
    assert marker.read_bytes() == b"keep"


@pytest.mark.parametrize("compact_neighbor", [False, True])
def test_restore_stays_outside_other_managed_generations(
    tmp_path, catalog, compact_neighbor
):
    source = generation(catalog, tmp_path, compress=not compact_neighbor)
    neighbor = generation(catalog, tmp_path, compress=compact_neighbor, day=1)
    neighbor_dir = Path(neighbor["path"])
    nested = neighbor_dir / "subdirectory"
    nested.mkdir()
    for parent in (neighbor_dir, nested):
        dest = parent / "restored.db"
        with pytest.raises(db.BackupError, match="outside all backup generations"):
            db.restore_backup(source["path"], str(dest))
        assert not dest.exists()
    # A timestamp-like ordinary sibling is outside the rotation set.
    ordinary = neighbor_dir.parent / "20261231T000000Z"
    ordinary.mkdir()
    dest = ordinary / "restored.db"
    db.restore_backup(source["path"], str(dest))
    generation(catalog, tmp_path, day=2, keep=1)
    assert not neighbor_dir.exists()
    assert titles(dest) == titles(catalog)


def test_partial_rotation_reports_only_completed_removals(
    tmp_path, catalog, monkeypatch
):
    kept = generation(catalog, tmp_path, compress=False)
    removed = generation(catalog, tmp_path, compress=True, day=1)
    remove_tree = db.shutil.rmtree

    def deny_one(path, *args, **kwargs):
        if str(path) == kept["path"]:
            raise PermissionError("generation is read-only")
        return remove_tree(path, *args, **kwargs)

    monkeypatch.setattr(db.shutil, "rmtree", deny_one)
    new = generation(catalog, tmp_path, day=2, keep=1)
    assert new["prune_errors"] == {kept["path"]: "generation is read-only"}
    assert new["pruned"] == [removed["path"]]
    assert new["generations_kept"] == [kept["path"], new["path"]]
    assert db.verify_backup(new["path"])["ok"]


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_restore_refuses_existing_destination_or_sidecar(tmp_path, catalog, suffix):
    run = generation(catalog, tmp_path, compress=True)
    dest = tmp_path / "target.db"
    existing = Path(str(dest) + suffix)
    existing.write_bytes(b"pre-existing bytes")
    with pytest.raises((FileExistsError, db.BackupError)):
        db.restore_backup(run["path"], str(dest))
    assert existing.read_bytes() == b"pre-existing bytes"
    if suffix:
        assert not dest.exists()


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink behavior")
def test_restore_leaves_existing_dangling_link_untouched(tmp_path, catalog):
    run = generation(catalog, tmp_path, compress=True)
    target = tmp_path / "missing.db"
    dest = tmp_path / "catalog-link.db"
    dest.symlink_to(target)
    with pytest.raises((FileExistsError, db.BackupError)):
        db.restore_backup(run["path"], str(dest))
    assert dest.is_symlink() and dest.readlink() == target
    assert not target.exists()


def test_restore_refuses_in_use_source_without_changing_live_wal(
    tmp_path, catalog, monkeypatch
):
    monkeypatch.setattr(db, "DB_PATH", str(catalog))
    run = generation(catalog, tmp_path, compress=True)
    with closing(sqlite3.connect(catalog)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO books(title) VALUES ('New live revision')")
        writer.commit()
        wal = Path(str(catalog) + "-wal")
        before = (catalog.read_bytes(), wal.read_bytes())
        with pytest.raises((FileExistsError, db.BackupError)):
            db.restore_backup(run["path"], str(catalog))
        assert (catalog.read_bytes(), wal.read_bytes()) == before
        assert titles(catalog)[-1] == ("New live revision",)


@pytest.mark.parametrize(
    "protected", ["configured", "recorded-source", "generation", "sidecar"]
)
def test_restore_refuses_protected_path_even_while_empty(
    tmp_path, catalog, monkeypatch, protected
):
    run = generation(catalog, tmp_path, compress=True)
    configured = tmp_path / "configured.db"
    monkeypatch.setattr(db, "DB_PATH", str(configured))
    catalog.unlink()
    destinations = {
        "configured": configured,
        "recorded-source": catalog,
        "generation": Path(run["path"]) / "extra.db",
        "sidecar": tmp_path / "catalog.db-wal",
    }
    dest = destinations[protected]
    with pytest.raises(db.BackupError):
        db.restore_backup(run["path"], str(dest))
    assert not dest.exists()
    assert db.verify_backup(run["path"])["ok"]


def test_competing_restore_cannot_overwrite_first_file(tmp_path, catalog, monkeypatch):
    run = generation(catalog, tmp_path, compress=True)
    dest = tmp_path / "race.db"
    link = os.link

    def new_file_first(source, target, *args, **kwargs):
        assert Path(target) == dest
        with dest.open("xb") as winner:
            winner.write(b"won the race")
        return link(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "link", new_file_first)
    with pytest.raises((FileExistsError, db.BackupError)):
        db.restore_backup(run["path"], str(dest))
    assert dest.read_bytes() == b"won the race"


@pytest.mark.parametrize("operation", ["create", "restore"])
def test_low_space_preserves_last_good_generation(
    tmp_path, catalog, monkeypatch, operation
):
    good = generation(catalog, tmp_path, compress=True, keep=1)
    original = db.shutil.disk_usage(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(db.shutil, "disk_usage", lambda path: original._replace(free=0))
        with pytest.raises((OSError, db.BackupError)):
            if operation == "create":
                generation(catalog, tmp_path, compress=True, day=1, keep=1)
            else:
                db.restore_backup(good["path"], str(tmp_path / "no-space.db"))
    assert not (tmp_path / "no-space.db").exists()
    assert db.list_backups(str(tmp_path / "backups")) == [good["path"]]
    db.restore_backup(good["path"], str(tmp_path / "after.db"))
    assert titles(tmp_path / "after.db") == titles(catalog)


@pytest.mark.skipif(os.name != "posix", reason="SIGKILL and fork are POSIX-only")
@pytest.mark.parametrize("operation", ["create", "restore"])
def test_process_death_before_publication_preserves_last_good_backup(
    tmp_path, catalog, operation
):
    good = generation(catalog, tmp_path, compress=True, keep=1)
    dest = tmp_path / "orphan.db"

    def kill_before_publish(staged, final):
        os.kill(os.getpid(), signal.SIGKILL)

    def interrupted():
        if operation == "create":
            db._publish_generation = kill_before_publish
            generation(catalog, tmp_path, compress=True, day=1, keep=1)
        else:
            os.link = kill_before_publish
            db.restore_backup(good["path"], str(dest))

    child = multiprocessing.get_context("fork").Process(target=interrupted)
    child.start()
    try:
        child.join(timeout=15)
        assert child.exitcode == -signal.SIGKILL
    finally:
        if child.is_alive():
            child.kill()
            child.join()
        child.close()

    assert not dest.exists()
    assert db.list_backups(str(tmp_path / "backups")) == [good["path"]]
    db.restore_backup(good["path"], str(dest))
    assert titles(dest) == titles(catalog)
