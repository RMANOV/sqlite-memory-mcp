"""Offline rejection tests. Use only the prepared cache. No changes to original inputs."""

from pathlib import Path
import tempfile
import shutil
import subprocess
import sys
import os

KIT = Path(__file__).resolve().parent
CACHE = Path(sys.argv[1]).resolve()
if not sys.flags.isolated:
    sys.exit("Use python3.12 -I negative.py CACHE")


def call(cmd, cwd):
    return subprocess.run(
        cmd, cwd=cwd, check=True, capture_output=True, text=True, timeout=90
    ).stdout.strip()


with tempfile.TemporaryDirectory() as d:
    top = Path(d)
    work = top / "cache"
    shutil.copytree(CACHE, work)
    dest = top / "deployment"
    sentinel = top / "do-not-touch.db"
    sentinel.write_bytes(b"PRE-EXISTING")
    env = dict(os.environ, SQLITE_MEMORY_DB=str(sentinel), PYTHONPATH="/nonexistent")

    def probe(label, reason):
        p = subprocess.run(
            [
                sys.executable,
                "-I",
                str(KIT / "pilot.py"),
                "install",
                str(work),
                str(dest),
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=top,
            timeout=120,
        )
        if (
            p.returncode == 0
            or reason not in p.stderr
            or sentinel.read_bytes() != b"PRE-EXISTING"
            or (dest / "receipt.json").exists()
        ):
            raise RuntimeError(
                label + " did not stop at the expected gate: " + p.stderr[-700:]
            )
        print("PASS rejected " + label + " (" + reason + ")")

    fake = work / "wheels/sqlite_memory_mcp-3.14.0-py3-none-any.whl"
    fake.write_bytes(b"unexpected")
    probe(
        "extra application wheel in dependency directory", "missing or unexpected files"
    )
    fake.unlink()
    bad = next((work / "wheels").glob("fastmcp-*.whl"))
    with bad.open("ab") as f:
        f.write(b"tamper")
    probe("altered FastMCP wheel", "Bad wheel hash")
    shutil.copyfile(CACHE / "wheels" / bad.name, bad)
    dest.mkdir()
    probe("existing installation directory", "Target must be new")
    dest.rmdir()
    repo = top / "git"
    base = ["git", "-c", "core.hooksPath=/dev/null"]
    call(base + ["init", "--template=", "-q", str(repo)], top)
    call(
        base
        + [
            "fetch",
            "--no-tags",
            str(work / "source.bundle"),
            "refs/heads/pin:refs/heads/pin",
        ],
        repo,
    )
    call(base + ["update-ref", "refs/heads/pin", "refs/heads/pin^"], repo)
    call(base + ["bundle", "create", str(top / "wrong.bundle"), "refs/heads/pin"], repo)
    shutil.copyfile(top / "wrong.bundle", work / "source.bundle")
    probe("valid Git history pinned to the parent", "Unexpected commit, tree or parent")
