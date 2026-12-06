# Rationyx MCP Kit 1.0.0

Use this kit to build and check SQLite Memory MCP on Linux x86-64 with
glibc 2.34+, CPython 3.12, venv and SQLite FTS5. The application is pinned to
[commit f07ce421](https://github.com/RMANOV/sqlite-memory-mcp/commit/f07ce42186af239741b5aeae2668fb85813479ce).
The August application tag `v3.13.5` lacks the approval-impact tool.
The kit and the application have separate version numbers.

## Verify before running

Use a clean directory with the four files in this release.
The [manifest](MANIFEST.json) binds the ZIP, application commit, wheel,
dependency locks and synthetic restore result. The [detached signature](MANIFEST.json.sig)
and [public key](rationyx-ed25519.pem) use Ed25519. This key was generated
for this release only. It has no third-party certification of company identity.
Confirm its SHA-256 fingerprint (DER SubjectPublicKeyInfo) over an independent
trusted channel. A key obtained alongside a download cannot establish its
publisher on its own. The GitHub web-flow key inside the kit verifies the
upstream Git commits separately.

Run these commands in Bash with OpenSSL 3, Python 3.12, GNU coreutils and unzip.
Stop on the first failure. Use a fresh directory each time.

```bash
set -euo pipefail
key=rationyx-ed25519.pem
expected=c1f9620a91c4a714c3d6ab127da04496a80a1f4a35b6c4530290d316ccb3be15
test "$(openssl pkey -pubin -in "$key" -outform DER | sha256sum | cut -d' ' -f1)" = "$expected"
openssl pkeyutl -verify -pubin -inkey "$key" -rawin -in MANIFEST.json -sigfile MANIFEST.json.sig
python3.12 -I - <<'PY'
import hashlib, json, pathlib
m = json.loads(pathlib.Path('MANIFEST.json').read_bytes())
a = m['artifact']
z = pathlib.Path('Rationyx-MCP-Kit-1.0.0.zip')
if m['tag'] != 'rationyx-mcp-v1.0.0' or a['filename'] != z.name:
    raise SystemExit('Unexpected release')
if z.stat().st_size != a['bytes'] or hashlib.sha256(z.read_bytes()).hexdigest() != a['sha256']:
    raise SystemExit('ZIP verification failed')
print('Verified', z.name)
PY
test ! -e Rationyx-MCP-Kit-1.0.0
unzip -q Rationyx-MCP-Kit-1.0.0.zip
cd Rationyx-MCP-Kit-1.0.0
cmp "../$key" "$key"
openssl pkeyutl -verify -pubin -inkey "../$key" -rawin -in SHA256SUMS -sigfile SHA256SUMS.sig
sha256sum --strict -c SHA256SUMS
```

## Build and test

Read the extracted `README.md` or `START-BG.md`. Git and GnuPG are required.
The preparation step downloads signed Git history and 69 third-party wheels.
The install and check steps can run offline. They use new directories and
a temporary synthetic database. They never require your live database.

```bash
python3.12 -I pilot.py prepare ../mcp-cache
python3.12 -I pilot.py install ../mcp-cache ../mcp-pilot --tests
python3.12 -I pilot.py check ../mcp-pilot
cat ../mcp-pilot/receipt.json
```

Check the new receipt for `status` and `restore.status` equal to `PASS`,
46 passing tests and the application wheel digest recorded in the signed
manifest. The drill verifies WAL recovery, exclusion of a later write, row
equality, database integrity, foreign keys and the installed doctor. Two
clean builds produced identical wheels on one host. GUI, bridge sync,
customer data and cross-host recovery remain outside this test.

[Download the kit](Rationyx-MCP-Kit-1.0.0.zip) · [Manual installation](../../docs/ops/PINNED_INSTALL.md) · [Verification record](../../docs/ops/RELEASE_CONFIDENCE.md)
