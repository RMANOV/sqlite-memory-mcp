# SQLite snapshots and offline restore

The CLI and Python API compress new backups with gzip by default. Existing generations keep their format. Both formats support listing, verification and restore with this version.

| Desired payload | CLI option for `create` | Python `db_utils.create_backup` | Manifest |
| --- | --- | --- | --- |
| `memory.db.gz` | Omit the option or use `--gzip` | Omit `compress` or pass `compress=True` | v2 |
| `memory.db` | `--no-gzip` | `compress=False` | v1 |

[Kit 1.1.0](../../releases/rationyx-mcp-v1.1.0/) installs the CLI with application 3.14.0.
The [original Kit 1.0.0](../../releases/rationyx-mcp-v1.0.0/) lacks this
command. Keep it separate. For installations reporting 3.13.5, check the
source revision because earlier checkouts shared that version with the kit.

Scripts that open `backup_path` directly with SQLite need the plain format. For either format, pass the generation directory from `path` to `verify_backup(path)` or `restore_backup(path, destination)`. The latter produces a fresh, uncompressed SQLite file.

## Verify and restore a test copy

With Kit 1.1.0, work outside the source checkout and replace `python` below
with `"$PILOT/venv/bin/python" -I` using the verified target directory as
`PILOT`. A separate [development checkout](../../README.md#development-install)
can run the commands as written from its root.

Use a private, dedicated backup directory and one writer. The commands below refer to an existing **test database** and fresh local paths. Never publish a database, metadata about private tables, a production path or its manifest.

~~~bash
python -m tools.memory_backup create ./test.db ./new-generations
python -m tools.memory_backup list ./new-generations
~~~

Replace the example value below with the `path` from the first command. It identifies the directory that holds both the payload and its manifest. The `backup_path` field identifies just the payload. Choose a new destination file in a private local directory outside backup generations and staging directories. Rotation can remove an entire generation, including files added by hand. Leave the live database and its SQLite sidecars in place.

~~~bash
generation='./new-generations/REPLACE_WITH_GENERATION_NAME'
python -m tools.memory_backup verify "$generation"
python -m tools.memory_backup restore "$generation" ./restored-test.db
~~~

A successful command exits with zero and prints JSON. Treat errors, nonzero exits, unreadable tables and unverified checksums as review items. After restoring, test a known record and the application's searches against the separate copy with the required SQLite extensions loaded. The built-in inspection may mark a virtual table unreadable if the module is absent. A successful quick check alone cannot certify retrieval.

## Scope and retention

- A snapshot covers SQLite rows, including committed changes in the write-ahead log. A direct copy of the active database file alone can miss those rows.
- Preserve external files such as [attachment blobs](BRIDGE_OPERATIONS.md#export-and-attachment-contract) separately. Test that restored records can still open their attachments.
- The CLI keeps all generations unless you pass a positive `--keep N`. The Python API defaults to seven, configurable with `SQLITE_MEMORY_BACKUP_GENERATIONS` or `generations=N`. Rotation counts both formats together. A v1 generation can therefore age out when a new v2 backup is made. Use a separate root when testing. The result lists completed removals in `pruned`. If removal fails after publication, `prune_errors` gives the affected paths and filesystem errors.

## Format and recovery

- The SQLite Online Backup API takes a consistent snapshot first. After the snapshot closes, gzip level 6 operates on the snapshot only. The v2 manifest records the archive size and hash in `backup_bytes` and `sha256`. The `snapshot_bytes` and `snapshot_sha256` fields identify the original snapshot. Both hashes are mandatory even if a caller passes `checksum=False`. That switch affects only plain backups. Restore checks the bytes before publishing the new database.
- Reserve space for both the snapshot and the archive during creation. Gzip verification needs space for the uncompressed snapshot in the system temporary directory, which can be on a different filesystem from the archive. Restore stages the snapshot in a private directory under the destination's parent so the final hard link stays on that filesystem. Allow extra space for SQLite temporary files. Do not extrapolate compression from synthetic data. Failures before publication can leave staging files after abrupt termination. Keep the last known good generation.
- Restore materializes and checks the snapshot privately, then publishes to an unused path without replacing an existing file. Use a local filesystem supporting hard links. Keep other writers away from the destination directory. The operation never switches the active database.
- gzip does not encrypt data. File hashes detect accidental changes against a trusted manifest. A party able to change both the manifest and files can replace both. Protect the backup root separately.

## Rollback

Pass `--no-gzip` or `compress=False` for subsequent plain snapshots. Preserve existing generations. Restore any gzip generation with the compatible tool into a separate new file before reverting to a version that only understands v1. This change installs no scheduled job and performs no migration of retained backups.

After a forced interruption, check for a private `.restore-*` directory next to the destination and `.incoming-*` below the backup root. A stopped process can leave the uncompressed snapshot inside `.restore-*` even when the requested output was never published. Check that the job has exited and recover from a separately verified generation before disposing of scratch files. The process-interruption tests do not simulate a power outage.
