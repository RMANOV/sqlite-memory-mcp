#!/usr/bin/env python3
"""Queue one native Codex message and record its metadata-only sender receipt."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
QUEUED = re.compile(
    rb"Queued message (" + UUID.encode() + rb") for thread (" + UUID.encode() + rb")\."
)


def thread_uuid(value: str) -> str:
    if re.fullmatch(UUID, value.lower()):
        return value.lower()
    raise argparse.ArgumentTypeError("expected a thread UUID")


def native_cli() -> list[str]:
    if os.name != "nt":
        executable = shutil.which("codex")
        if executable:
            return [executable]
    else:
        executable = shutil.which("codex.exe")
        if executable:
            return [executable]

        shim = shutil.which("codex.cmd")
        if shim:
            prefix = Path(shim).parent
            script = prefix / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
            node = prefix / "node.exe"
            node = str(node) if node.is_file() else shutil.which("node.exe")
            if script.is_file() and node:
                return [node, str(script)]
    raise FileNotFoundError(
        "Codex CLI executable or npm entry point was not found on PATH"
    )


def input_sha256(message: str) -> str:
    canonical = json.dumps(
        [{"type": "text", "text": message, "text_elements": []}],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def sender_metadata(env: dict[str, str]) -> dict[str, str]:
    if env.get("CLAUDECODE") == "1" or env.get("CLAUDE_CODE_SESSION_ID"):
        runtime, sender = "claude", env.get("CLAUDE_CODE_SESSION_ID", "")
    else:
        runtime, sender = "codex", env.get("CODEX_THREAD_ID", "")
    if re.fullmatch(UUID, sender.lower()):
        return {"sender_uuid": sender.lower(), "sender_runtime": runtime}
    return {}


def write_receipt(codex_home: Path, receipt: dict[str, str]) -> None:
    directory = codex_home / "native-service-receipts" / receipt["thread_id"]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / (receipt["receipt_id"] + ".json")
    fd, temporary = tempfile.mkstemp(dir=directory, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(receipt, file, sort_keys=True)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        # Publish only a complete file and never overwrite an existing receipt.
        os.link(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", required=True, type=thread_uuid)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--message", help="Exact text. Use --message=TEXT for a leading dash."
    )
    group.add_argument(
        "--message-file",
        type=Path,
        help="Read exact UTF-8 text including line endings.",
    )
    args = parser.parse_args(argv)
    env = dict(os.environ, CODEX_DEBATE_WRAPPER_BYPASS="1")
    try:
        message = (
            args.message
            if args.message_file is None
            else args.message_file.read_bytes().decode("utf-8")
        )
        if "\0" in message:
            raise ValueError("the message contains a NUL character")
        digest = input_sha256(message)
        command = native_cli()
    except (OSError, ValueError) as error:
        print(f"Native queue was not invoked: {error}", file=sys.stderr)
        return 2

    try:
        result = subprocess.run(
            [*command, "queue", "--thread", args.thread, f"--message={message}"],
            env=env,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(
            f"Native queue result is unconfirmed ({type(error).__name__}). Check the queue before any resend.",
            file=sys.stderr,
        )
        return 2

    if result.stderr:
        sys.stderr.buffer.write(result.stderr)
    status = result.returncode
    queued = QUEUED.fullmatch(result.stdout.strip()) if status == 0 else None
    if queued and queued[2].decode("ascii") == args.thread:
        receipt = {
            "thread_id": args.thread,
            "receipt_id": queued[1].decode("ascii"),
            "input_sha256": digest,
            **sender_metadata(env),
        }
        try:
            codex_home = Path(env.get("CODEX_HOME") or (Path.home() / ".codex"))
            write_receipt(codex_home, receipt)
        except OSError as error:
            print(
                f"Native queue accepted this message. Sender receipt write failed: {error}. Do not resend.",
                file=sys.stderr,
            )
            status = 2
    elif status == 0:
        print(
            "Native queue result is unconfirmed. Check the queue before any resend.",
            file=sys.stderr,
        )
        status = 2
    if result.stdout:
        sys.stdout.buffer.write(result.stdout)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
