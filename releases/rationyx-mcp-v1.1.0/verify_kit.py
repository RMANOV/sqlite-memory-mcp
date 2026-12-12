"""Verify the Rationyx MCP Kit 1.1.0 release archive before extracting any installer."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import zipfile

PRINCIPAL = "RATIONYX-EOOD-Release-Signing-Key-v1"
NAMESPACE = "rationyx-manifest-v1"
PURPOSE = (
    "Headless installation of SQLite Memory MCP 3.14.0 and verification "
    "of upgrade, gzip recovery and rollback from Kit 1.0.0"
)
KIT = "Rationyx-MCP-Kit-1.1.0.zip"
ZIP_SHA = "af1e58b254082a398da81aecdfa4bf6348d7b891160ee4466365924a6208626a"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read_archive(path):
    """Read one bounded snapshot of a regular download from a private directory."""
    limit = 2_000_000
    before = path.lstat()
    require(stat.S_ISREG(before.st_mode), "Expected a regular archive file")
    require(0 < before.st_size <= limit, "Unexpected archive size")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        require(stat.S_ISREG(opened.st_mode), "Expected a regular archive file")
        require(os.path.samestat(before, opened), "Archive changed during open")
        data = stream.read(limit + 1)
    require(len(data) == before.st_size, "Archive size changed during read")
    return data


def verify(archive, digest, pin):
    require(re.fullmatch("[a-f0-9]{64}", digest), "Invalid manifest hash")
    require(re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", pin), "Invalid fingerprint")
    with zipfile.ZipFile(io.BytesIO(read_archive(archive))) as source:
        entries = source.infolist()
        require(len(entries) == len(set(source.namelist())) == 13, "Unexpected inventory")
        for item in entries:
            require(item.file_size <= 500_000, "Unexpected member size")
            # The published RTP container is a POSIX archive. Do not accept
            # repackaged copies with ambiguous or missing file types.
            require(
                item.create_system == 3 and stat.S_ISREG(item.external_attr >> 16),
                "Expected POSIX regular entries in the original distribution",
            )
            require(item.filename == item.orig_filename, "Ambiguous name")
        raw = source.read("manifest.json")
        require(hashlib.sha256(raw).hexdigest() == digest, "Unexpected manifest")
        public = Path(__file__).with_name("release-v1.pub").read_text("ascii").split()
        require(len(public) == 3 and public[0] == "ssh-ed25519", "Invalid public key")
        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            key = path / "release.pub"
            key.write_text(" ".join(public[:2]) + "\n", encoding="ascii")
            result = subprocess.check_output(
                ["ssh-keygen", "-lf", key, "-E", "sha256"], text=True
            )
            require(result.split()[1] == pin, "Untrusted public key")
            signers = path / "allowed_signers"
            signers.write_text(
                f'{PRINCIPAL} namespaces="{NAMESPACE}" ssh-ed25519 {public[1]}\n',
                encoding="ascii",
            )
            sig = path / "manifest.sig"
            sig.write_bytes(source.read("manifest.json.sig"))
            subprocess.run(
                ["ssh-keygen", "-Y", "verify", "-I", PRINCIPAL, "-n", NAMESPACE,
                 "-f", signers, "-s", sig],
                input=raw, check=True,
            )
        manifest = json.loads(raw)
        expected = {
            "schema": NAMESPACE,
            "project": "sqlite-memory-mcp",
            "publisher": {"name": "Rationyx EOOD", "uic": "208888761"},
            "package_id": "rationyx-mcp-kit", "version": "1.1.0",
            "purpose": PURPOSE, "classification": "public",
            "signature": {"algorithm": "ssh-ed25519", "namespace": NAMESPACE,
                          "principal": PRINCIPAL, "fingerprint": pin},
        }
        require(all(manifest[k] == v for k, v in expected.items()), "Wrong release")
        require(manifest["authorizes_action"] is False, "Unexpected authority")
        names = {"manifest.json", "manifest.json.sig"}
        for row in manifest["files"]:
            require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]+", row["path"]), "Bad path")
            member = "payload/" + row["path"]
            require(member not in names, "Duplicate file")
            names.add(member)
            body = source.read(member)
            require(len(body) == row["bytes"], "Size mismatch")
            require(hashlib.sha256(body).hexdigest() == row["sha256"], "Hash mismatch")
        require(names == set(source.namelist()), "File list mismatch")
        installer = source.read("payload/" + KIT)
        require(hashlib.sha256(installer).hexdigest() == ZIP_SHA, "Installer mismatch")
        return installer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--fingerprint", required=True)
    parser.add_argument("--output", type=Path, help="Save the verified installer to a new file")
    args = parser.parse_args()
    installer = verify(args.archive, args.manifest_sha256, args.fingerprint)
    if args.output:
        with args.output.open("xb") as target:
            target.write(installer)
    print("PASS Rationyx MCP Kit 1.1.0 signature and 11 files. Integrity only.")


if __name__ == "__main__":
    main()
