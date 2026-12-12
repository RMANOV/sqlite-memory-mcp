"""Reproduce the installation ZIP from a reviewed, read-only checkout."""
import argparse
import hashlib
from pathlib import Path
import zipfile


def assemble(dest):
    root = Path(__file__).resolve().parent / "kit"
    sums = root / "SHA256SUMS"
    expected = {"SHA256SUMS": hashlib.sha256(sums.read_bytes()).hexdigest()}
    for line in sums.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        if name in expected:
            raise ValueError(f"Duplicate entry {name}")
        expected[name] = digest
    paths = {}
    for p in root.rglob("*"):
        if p.is_symlink() or not (p.is_dir() or p.is_file()):
            raise ValueError("Unexpected kit member")
        if p.is_file():
            paths[p.relative_to(root).as_posix()] = p.read_bytes()
    if {n: hashlib.sha256(b).hexdigest() for n, b in paths.items()} != expected:
        raise ValueError("Kit files differ from SHA256SUMS")
    with zipfile.ZipFile(dest, "x") as archive:
        for name, body in sorted(paths.items()):
            info = zipfile.ZipInfo("Rationyx-MCP-Kit-1.1.0/" + name, (2026, 12, 12, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, body)
    print(hashlib.sha256(dest.read_bytes()).hexdigest(), dest.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_zip", type=Path)
    assemble(parser.parse_args().new_zip)
