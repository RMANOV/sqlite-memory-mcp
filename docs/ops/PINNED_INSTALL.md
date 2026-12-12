# Repeatable headless pilot on Linux

This manual procedure reproduces **Kit 1.0.0 only**. For 3.14.0 with gzip
recovery, follow the [Kit 1.1.0 instructions](../../releases/rationyx-mcp-v1.1.0/)
in a fresh environment. Keep these older lock files separate.

The Kit 1.0.0 application source is [RMANOV/sqlite-memory-mcp at f07ce421](https://github.com/RMANOV/sqlite-memory-mcp/commit/f07ce42186af239741b5aeae2668fb85813479ce).
This December 2026 commit follows [PR 27](https://github.com/RMANOV/sqlite-memory-mcp/pull/27)
and includes [PR 28](https://github.com/RMANOV/sqlite-memory-mcp/pull/28).
The package still reports `3.13.5`. The August tag `v3.13.5` lacks
`explain_approval_impact`. Record the full commit and the wheel SHA-256.

Use Bash, Git, GnuPG, curl and a trusted CPython 3.12 with venv, pip and
SQLite FTS5 on Linux x86-64 with glibc 2.34 or later. The reference build
used CPython 3.12.16, SQLite 3.53.1 and zlib 1.3.2. Other build environments
may produce different bytes. Stop on any difference and investigate.

Start at the root of a reviewed copy of **these instructions and their
[pins](pins/)**. They are separate inputs from the historical application commit.
Verify the lock files against an independently approved copy before use.
Keep the documentation directory in place. Run the blocks in order in one
fresh Bash shell. No client registration, GUI, sync or customer data is needed.

## 1. Acquire and verify the source

Confirm the expected commit and the [GitHub web-flow key](https://github.com/web-flow.gpg)
fingerprint through your own trusted channel. The signatures identify GitHub's
web signing service. They do not establish personal authorship or code safety.

```bash
set -euo pipefail
umask 022
L="$PWD/docs/ops/pins"
test -r "$L/all.lock"
PIN=f07ce42186af239741b5aeae2668fb85813479ce
PARENT=4c818b82e854e755f9fb7233587c94be8d5a2591
KEY=968479A1AFF927E37D1A566BB5690EEEBB952194
URL=https://github.com/RMANOV/sqlite-memory-mcp.git
PILOT=$(mktemp -d "$HOME/sqlite-pilot.XXXXXXXX")
export PILOT
cd "$PILOT"
mkdir -m 700 gpg home logs wheels dist
export GNUPGHOME="$PILOT/gpg" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
curl -fsS --proto '=https' https://github.com/web-flow.gpg | gpg --dearmor > "$GNUPGHOME/pubring.gpg"
git init -q --template= --object-format=sha1 repo
git -C repo remote add origin "$URL"
test "$(git -C repo remote get-url origin)" = "$URL"
git -C repo -c http.followRedirects=false -c fetch.fsckObjects=true fetch --no-tags origin "$PIN"
test "$(git -C repo rev-parse FETCH_HEAD)" = "$PIN"
test "$(git -C repo rev-parse "$PIN^")" = "$PARENT"
test "$(git -C repo rev-parse "$PIN^{tree}")" = 43f7d59fda6058b17f59ff344e8b3dd3e79ca7c2
git -C repo fsck --strict --no-dangling
for REV in "$PIN" "$PARENT"; do
  git -C repo verify-commit --raw "$REV" 2> "$REV.sig"
  grep -F "[GNUPG:] VALIDSIG $KEY " "$REV.sig"
done
git -C repo checkout -q --detach "$PIN"
test "$(git -C repo rev-parse HEAD)" = "$PIN"
test -z "$(git -C repo status --porcelain --ignored)"
git -C repo checkout-index -a --prefix="$PILOT/source/"
```

## 2. Stage only third-party wheels

The [combined lock](pins/all.lock) lists the 69 unique third-party wheels,
including build and test tools. No public index supplies the application.
Confirm that the files remain approved and review advisories before each pilot.
If a wheel disappears or is withdrawn, stop and review a new lock.

```bash
export PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1
python3.12 -I -m pip --isolated --disable-pip-version-check --no-cache-dir download \
  --index-url https://pypi.org/simple --only-binary=:all: --no-deps \
  --require-hashes -r "$L/all.lock" -d "$PILOT/wheels"
```

## 3. Build and install offline

Keep the builder and runtime separate. Use the verified application wheel
from a private directory. The offline application lock applies only to that
directory. Never send the application name to a public index.

```bash
export SOURCE_DATE_EPOCH=1796483039 TZ=UTC PYTHONHASHSEED=0
export PIP_NO_INDEX=1 PYTHONNOUSERSITE=1 PYTHONSAFEPATH=1
unset PYTHONPATH PYTHONHOME
export FASTMCP_CHECK_FOR_UPDATES=off FASTMCP_SHOW_SERVER_BANNER=false FASTMCP_TELEMETRY_MODE=off
export HOME="$PILOT/home" SQLITE_MEMORY_LOG_DIR="$PILOT/logs"
export SQLITE_MEMORY_DB="$PILOT/synthetic.db"
get_locked() {
  "$1/bin/python" -I -m pip --isolated --disable-pip-version-check --no-cache-dir install \
    --no-index --find-links "$2" --only-binary=:all: --require-hashes --no-deps -r "$L/$3.lock"
}
python3.12 -I -m venv build
get_locked build wheels build
build/bin/python -I -m pip --isolated --no-cache-dir wheel --no-index \
  --no-build-isolation --no-deps -w dist ./source
echo 'dbc1185b8ea5b2103c474454b6ab0d6bd0c4f6813bda84dd996a71cd74bf4878  dist/sqlite_memory_mcp-3.13.5-py3-none-any.whl' | sha256sum -c -
python3.12 -I -m venv venv
get_locked venv wheels bootstrap
get_locked venv wheels runtime
get_locked venv dist application
venv/bin/python -I -m pip check
export PATH="$PILOT/venv/bin:$PATH"
```

## 4. Accept the installed wheel

Keep the synthetic database in the new, private directory. The doctor can
initialize a database and the demo writes rows. Never pass an existing file
to the demo. A successful doctor checks required items only. It cannot prove
that a specific tool is callable.

```bash
test ! -e "$SQLITE_MEMORY_DB"
"$PILOT/venv/bin/sqlite-memory-doctor" --db "$SQLITE_MEMORY_DB" --json > doctor.json
"$PILOT/venv/bin/sqlite-memory-demo" --db "$SQLITE_MEMORY_DB" --json > demo.json
"$PILOT/venv/bin/sqlite-memory-doctor" --db "$SQLITE_MEMORY_DB" --json > after.json
venv/bin/python -I repo/scripts/registry_smoke.py
venv/bin/python -I - <<'PY'
import asyncio, json, os, pathlib, sqlite3, sys
from importlib.metadata import version
from fastmcp import Client
from intel_server import mcp as intel
from unified_server import mcp as unified
from pathlib import Path
import approval_impact
assert version("sqlite-memory-mcp") == "3.13.5"
assert pathlib.Path(approval_impact.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
db = os.environ["SQLITE_MEMORY_DB"]
for f in ("doctor.json", "after.json"):
    report = json.loads(Path(f).read_text())
    assert report["ok"] is True and report["db_path"] == db
demo = json.loads(Path("demo.json").read_text())
assert demo["db_path"] == db and demo["project"] == "sqlite-memory-demo"
with sqlite3.connect(Path(db).as_uri()+"?mode=ro", uri=True) as conn:
    assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    rows = conn.execute("SELECT type,reminder_at,recurring FROM tasks WHERE project=? ORDER BY type",
                        (demo["project"],)).fetchall()
    assert [r[0] for r in rows] == ["note", "task"] and all(rows[1][1:])
    assert conn.execute("SELECT count(*) FROM observations").fetchone() == (2,)
    assert conn.execute("SELECT count(*) FROM entities").fetchone() == (1,)
args = json.loads(Path("repo/docs/approval-impact.md").read_text().split("```json")[1].split("```")[0])
async def check():
    for server, count in ((intel, 64), (unified, 110)):
        async with Client(server) as client:
            names = [t.name for t in await client.list_tools()]
            assert len(names) == count and "explain_approval_impact" in names
            for n in (2, 1):
                body = dict(args, observations=args["observations"][:n])
                out = (await client.call_tool("explain_approval_impact", body)).data
                assert out["authorizes_action"] is False
                assert out["provenance"] == "caller_supplied_not_verified"
                assert [r["action_id"] for r in out["affected"]] == ["reminder-A"]
                assert [r["action_id"] for r in out["no_observed_change"]] == (["reminder-B"] if n==2 else [])
                assert [r["action_id"] for r in out["unresolved"]] == ([] if n==2 else ["reminder-B"])
asyncio.run(check())
print("PASS installed wheel, synthetic SQLite and both approval-impact servers")
PY
printf 'Pilot directory: %s\n' "$PILOT"
```

The Core smoke test uses stdio. The two feature probes above use FastMCP's
in-process client against the installed wheel. Neither comparison gives
permission to act. Separate operator approval and source verification remain
the caller's responsibility.

## 5. Run the focused source tests

Use a separate test environment and the clean checkout. Keep test packages
out of the runtime. The reference result is 46 passes across five files.

```bash
python3.12 -I -m venv qa
get_locked qa wheels bootstrap
get_locked qa wheels runtime
get_locked qa wheels test
get_locked qa dist application
qa/bin/python -I -m pip check
(
  cd repo
  export PATH="$PILOT/qa/bin:$PATH" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
  "$PILOT/qa/bin/python" -I -m pytest -q tests/test_install_demo_flow.py \
    tests/test_approval_impact.py tests/test_pyproject_manifest_completeness.py \
    tests/test_surface_contract.py tests/test_surface_contract_guard.py
)
```

Retain the commit, lock digests, wheel digest, doctor JSON and test output.
Stop on a failed check. Do not register a client until the database location,
permissions and tool selection are approved. For rollback, leave the previous
environment and its database intact and switch back to its absolute executable
path. Never point an older version at a database changed by a newer version
without a separately tested restore. Close this shell to discard its environment.
