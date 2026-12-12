# Rationyx MCP Kit 1.1.0

This kit installs SQLite Memory MCP 3.14.0 for Linux x86-64, glibc 2.34 or newer, CPython 3.12 with venv and SQLite FTS5. It requires Git and GnuPG. The offline test harness also requires libseccomp.so.2. The profile covers headless Core, Intel and Unified servers. Desktop, optional services, personal databases and credentials are outside the test.

## Establish trust first

A ZIP by itself is insufficient for release acceptance. Before executing a distribution, obtain the approved manifest digest and the Release v1 public key fingerprint through independent channels. Verify the detached OpenSSH signature on the outer RTP manifest and check the whole payload. The expected project is sqlite-memory-mcp, package rationyx-mcp-kit, version 1.1.0. Stop if the signature is absent or invalid, the issuer or purpose differs, or the approval digest does not match. Local unsigned review copies are for isolated engineering tests only. Never run an unverified kit with a real database.

The SHA256SUMS inside this directory helps detect accidental changes after extraction. The GitHub web-flow signatures cover upstream commit f4d306e2bdb03116d98d5dd4f70b1fb035aaceda and its parent. The 3.14.0 application adds the included application.patch to that exact base. This patch changes the version, documentation and changelog only. The installer checks the patch digest, resulting Git tree, version and rebuilt wheel against pinned values. No GitHub signature is claimed for the local delta.

## Install into a fresh environment

Use a trusted CPython 3.12 interpreter. From this directory use new private paths for CACHE and TARGET. The online step fetches public source and 69 locked wheels including build and test dependencies. Do not mix the 1.0.0 cache and source bundle with the new cache.

```bash
set -eu
umask 077
WORK="$(mktemp -d "$HOME/kit-110.XXXXXXXX")"
CACHE="$WORK/cache"
TARGET="$WORK/pilot"
sha256sum --strict -c SHA256SUMS
python3.12 -IB pilot.py prepare "$CACHE"
python3.12 -IB deny_ip.py pilot.py install "$CACHE" "$TARGET" --tests
python3.12 -IB deny_ip.py pilot.py check "$TARGET"
python3.12 -IB deny_ip.py negative.py "$CACHE"
```

Preparation requires network access. To install on a similar offline host transfer the complete prepared cache and the verified kit, then start at the install step. The harness blocks creation of IPv4 and IPv6 sockets in child processes. Use a disposable account or VM for full system isolation. A prepared cache is required even for offline builds.

Accept a target only if the commands exit successfully and the new TARGET/receipt.json reports PASS, version 3.14.0, the locked application hash, successful backup_cli checks and 130 passed tests. The standalone check repeats the installed application, database and stdio probes. It does not rerun pytest. A failure may leave a partial target. Keep it inactive and retry with a fresh target. These commands do not update any MCP registration.

## Transition and rollback

Keep the original signed Kit 1.0.0 and its environment untouched. It pins a 3.13.5 build without the backup CLI. Use the new interpreter from a directory outside either source checkout. Example paths below are for disposable data only.

```bash
"$TARGET/venv/bin/sqlite-memory-demo" --db "$WORK/demo.db" --json
"$TARGET/venv/bin/python" -I -m tools.memory_backup create "$WORK/demo.db" "$WORK/gzip"
"$TARGET/venv/bin/python" -I -m tools.memory_backup create "$WORK/demo.db" "$WORK/legacy" --no-gzip
"$TARGET/venv/bin/python" -I -m tools.memory_backup list "$WORK/gzip"
```

Set GENERATION to the directory returned in the create result's path field. The backup_path field points only to the data file. Choose a new destination outside managed generations.

```bash
"$TARGET/venv/bin/python" -I -m tools.memory_backup verify "$GENERATION"
"$TARGET/venv/bin/python" -I -m tools.memory_backup restore "$GENERATION" "$WORK/restored.db"
"$TARGET/venv/bin/sqlite-memory-doctor" --db "$WORK/restored.db" --json
```

For rollback, restore gzip v2 to a fresh plain database with 3.14.0 first. Check that copy with the old environment and rehearse application reads before switching writers. Kit 1.0.0 reads plain v1 generations only. Keep at least one verified v1 generation outside shared rotation. CLI retention is unlimited unless --keep is specified. The Python API defaults to seven generations across both formats. Back up external attachments separately. Gzip provides compression only. Allow room for the uncompressed snapshot. Never copy a live SQLite main file without accounting for committed WAL entries.
