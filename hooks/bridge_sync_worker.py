#!/usr/bin/env python3
"""Background worker: runs the canonical bridge sync with error handling.

Spawned by bridge_auto_sync.py hook. Runs detached from Claude session.
Pull imports remote tasks into local DB, then push exports merged state.
Handles: remote-ahead (auto-rebase), conflicts, network errors.
Writes notifications for the hook to pick up on next tool call.
A policy outage sends one alert once two refused cycles lie at least 25 minutes
apart with no successful sync between them, and one confirmation after the first
successful sync; an outage that syncs again sooner is only logged. Alerts go
through the optional bridge-alert.json channel command; an alert the channel did
not accept is retried on the next cycle. One worker at a time delivers, after
the sync lock is released.
Whatever else stops the bridge, a silence alert opens one task once no sync has
succeeded for 90 minutes of awake time, and closes it after the next sync. It is
checked in a thread when a run starts, so a run that hangs or is stopped at the
time limit still alerts and a slow channel never delays the sync, and again after
the run's alert pass.

ARCHITECTURE NOTE — NOT a duplicate of ../bridge_sync_worker.py (authoritative sync engine):
  - THIS file: orchestration wrapper — locking, failure counter, notifications,
    calls bridge_server.bridge_push (the canonical pull/merge/export/push tool)
  - ../bridge_sync_worker.py: low-level sync engine — called by task_tray.py's Sync
    button, imports db_utils directly, no MCP server dependency

These two files serve different layers and must NOT be merged or replaced with
a thin delegate. Fix bugs in each independently; keep this comment updated.
bridge_auto_sync.py now prefers this repo copy and only falls back to the
legacy deployed copy under ~/.claude/hooks if needed.
"""

import glob
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import asyncio
import inspect
import logging

LOCK_FILE = os.path.expanduser("~/.claude/memory/.bridge_sync.lock")
LAST_SYNC = os.path.expanduser("~/.claude/memory/.bridge_last_sync")
DIRTY_FLAG = os.path.expanduser("~/.claude/memory/.bridge_dirty")
NOTIFY_FILE = os.path.expanduser("~/.claude/memory/.bridge_notification")
LOG_FILE = os.path.expanduser("~/.claude/memory/bridge_sync.log")
SERVER_DIR = os.path.expanduser("~/.claude/mcp_servers/sqlite_memory")
BRIDGE_REPO = os.path.expanduser("~/.claude/memory/bridge")
FAIL_COUNTER = os.path.expanduser("~/.claude/memory/.bridge_fail_count")
# Outage state: the marker exists while the policy refuses; after a successful
# sync it moves to a per-outage pending file until the confirmation is delivered.
POLICY_REFUSED_MARKER = os.path.expanduser("~/.claude/memory/.bridge_policy_refused")
POLICY_RECOVERED_PREFIX = os.path.expanduser(
    "~/.claude/memory/.bridge_policy_recovered-"
)
ALERT_TIMEOUT_SECONDS = 30
# Held while one worker changes the outage state; a dead holder's claim expires.
ALERT_CLAIM = os.path.expanduser("~/.claude/memory/.bridge_alert_claim")
ALERT_CLAIM_STALE_SECONDS = 300
# The refusal alert waits until the refused cycles span this long, so a single
# refused cycle (a network blip during the GitHub check) never opens a task.
ALERT_MIN_OUTAGE_SECONDS = 25 * 60
# Silence watchdog: no successful sync for this long while awake opens one task,
# whatever stopped the sync (a failing import, a blocked bridge repo, ...).
SILENCE_STATE = os.path.expanduser("~/.claude/memory/.bridge_silence")
SILENCE_ALERT_SECONDS = 90 * 60
# BridgeSync30m runs the worker every 30 minutes, so a longer pause between two
# checks means sleep or power off; the quiet time starts again after it.
SILENCE_GAP_SECONDS = 45 * 60
TIME_FORMAT = "%Y-%m-%dT%H:%M:%S"
MAX_FAILURES = 2  # warning threshold only; auto-sync keeps retrying
MAX_DRAIN_CYCLES = 3

logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


def notify(level, message):
    """Write notification for hook to pick up."""
    try:
        payload = {
            "level": level,  # info, warning, error
            "message": message,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        with open(NOTIFY_FILE, "w") as f:
            json.dump(payload, f, ensure_ascii=False)
        logging.log(
            {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}[
                level
            ],
            message,
        )
    except OSError:
        pass


def _alert_config_path():
    """Channel config beside the bridge policy; without it alerts are only logged."""
    configured = os.environ.get("SQLITE_MEMORY_BRIDGE_ALERT")
    if configured:
        return os.path.expanduser(configured)
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(config_home, "sqlite-memory-mcp", "bridge-alert.json")


def _alert_text(event, state):
    host = socket.gethostname()
    if state.get("kind") == "silence":
        if event == "refused":
            return (
                f"Мостът не е синхронизирал на {host} от {state.get('since', '?')}: "
                f"над {SILENCE_ALERT_SECONDS // 60} мин. будно време без успешна "
                "синхронизация. Причината е в bridge_sync.log."
            )
        return (
            f"Мостът синхронизира отново на {host} от "
            f"{state.get('recovered_at', '?')}. Без синхронизация от "
            f"{state.get('since', '?')}."
        )
    if event == "refused":
        return (
            f"Политиката на моста отказва синхронизация на {host} "
            f"от {state.get('since', '?')}. Причина: {state.get('reason', '?')}."
        )
    return (
        f"Мостът синхронизира отново на {host} от {state.get('recovered_at', '?')}: "
        f"{state.get('tasks', '?')} задачи. Прекъсване от {state.get('since', '?')}, "
        f"отказани цикли: {state.get('refused_cycles', '?')}."
    )


def _deliver_alert(event, state):
    """Pipe one alert as JSON to the configured channel command. Never raises.

    True means delivered, or only logged because no channel is configured;
    False keeps the event pending for the next cycle.
    """
    text = _alert_text(event, state)
    path = _alert_config_path()
    try:
        with open(path, encoding="utf-8") as f:
            argv = json.load(f).get("argv")
    except FileNotFoundError:
        logging.warning("BRIDGE ALERT %s (no channel configured): %s", event, text)
        return True
    except (OSError, ValueError, AttributeError) as exc:
        logging.warning("BRIDGE ALERT %s not sent: unreadable %s: %s", event, path, exc)
        return False
    if not (
        isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv)
    ):
        logging.warning(
            "BRIDGE ALERT %s not sent: %s needs a non-empty argv list", event, path
        )
        return False
    payload = {**state, "event": event, "host": socket.gethostname(), "text": text}
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            timeout=ALERT_TIMEOUT_SECONDS,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logging.warning("BRIDGE ALERT %s not sent: %s", event, exc)
        return False
    if proc.returncode:
        logging.warning(
            "BRIDGE ALERT %s channel exited %s: %s",
            event,
            proc.returncode,
            proc.stderr.decode("utf-8", "replace").strip()[-300:],
        )
        return False
    logging.info("BRIDGE ALERT %s sent", event)
    return True


def _read_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path, state, exclusive=False):
    """Write a whole state file through a temporary file in the same folder.

    A worker stopped mid-write leaves the previous file, never half of one.
    With exclusive=True the file is published only while it does not exist.
    Returns False when nothing was published.
    """
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(
            prefix=".bridge_alert-", suffix=".tmp", dir=os.path.dirname(path)
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        if exclusive:
            os.link(tmp, path)  # refuses an existing file
        else:
            os.replace(tmp, path)
        return True
    except FileExistsError:
        return False
    except OSError as exc:
        logging.warning("BRIDGE ALERT: cannot write %s: %s", path, exc)
        return False
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _claim_alert_state():
    """Let one worker at a time change the outage state and deliver its alerts."""
    for _ in range(2):
        try:
            os.close(os.open(ALERT_CLAIM, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return True
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(ALERT_CLAIM)
                if age < ALERT_CLAIM_STALE_SECONDS:
                    return False
                os.unlink(ALERT_CLAIM)  # left by a worker that died holding it
            except OSError:
                return False
        except OSError:
            return False
    return False


def _now():
    return time.strftime(TIME_FORMAT)


def _outage_confirmed(state):
    """True once the outage deserves a task: its refusal was already delivered, or
    its refused cycles span ALERT_MIN_OUTAGE_SECONDS from the first to the latest.
    Unreadable times alert rather than stay silent."""
    if state.get("refused_delivered"):
        return True
    try:
        first = time.mktime(time.strptime(state["since"], TIME_FORMAT))
        latest = time.mktime(time.strptime(state["last_refused_at"], TIME_FORMAT))
    except (KeyError, TypeError, ValueError, OverflowError):
        return True
    return latest - first >= ALERT_MIN_OUTAGE_SECONDS


def _close_outage(state, tasks_count):
    """Hand the outage over to a pending confirmation after a successful sync."""
    key = "".join(ch for ch in str(state["since"]) if ch.isalnum())
    pending = dict(state, recovered_at=_now(), tasks=tasks_count)
    if _write_state(f"{POLICY_RECOVERED_PREFIX}{key}.json", pending):
        try:
            os.unlink(POLICY_REFUSED_MARKER)
        except OSError:
            pass  # a later sync repeats the hand-over; ClickUp skips a closed task


def _watch_silence():
    """Alert once no sync has succeeded for SILENCE_ALERT_SECONDS of awake time.

    Runs under the claim when a run starts and again at the end of its alert
    pass. Any change of LAST_SYNC
    counts as a sync, whichever worker wrote it. A pause longer than
    SILENCE_GAP_SECONDS since the previous check means sleep or power off, so the
    quiet time starts again. A confirmed policy outage keeps its own task. An open
    silence outage stays until its confirmation is accepted, never before its alert.
    """
    now = time.mktime(time.strptime(_now(), TIME_FORMAT))
    state = _read_state(SILENCE_STATE)
    try:
        with open(LAST_SYNC, encoding="utf-8") as f:
            seen = f.read().strip()
    except OSError:
        seen = ""
    synced = bool(seen) and seen != state.get("sync_seen")
    checked, quiet_since = state.get("checked"), state.get("quiet_since")
    awake = (
        isinstance(checked, (int, float)) and 0 <= now - checked <= SILENCE_GAP_SECONDS
    )
    if synced or not awake or not isinstance(quiet_since, (int, float)):
        quiet_since = now
    outage = state.get("outage") if isinstance(state.get("outage"), dict) else None
    policy = _read_state(POLICY_REFUSED_MARKER)
    if (
        outage is None
        and now - quiet_since >= SILENCE_ALERT_SECONDS
        and not (policy.get("since") and _outage_confirmed(policy))
    ):
        try:
            last = time.localtime(float(seen))
        except (ValueError, OverflowError, OSError):
            last = time.localtime(quiet_since)
        outage = {
            "kind": "silence",
            "since": time.strftime(TIME_FORMAT, last),
            "delivered": False,
        }
    if outage:
        if synced:
            outage.setdefault("recovered_at", _now())
        if not outage.get("delivered"):
            outage["delivered"] = _deliver_alert("refused", outage)
        if (
            outage["delivered"]
            and outage.get("recovered_at")
            and _deliver_alert("recovered", outage)
        ):
            outage = None
    new_state = {"checked": now, "quiet_since": quiet_since, "sync_seen": seen}
    if outage:
        new_state["outage"] = outage
    _write_state(SILENCE_STATE, new_state)


def _check_silence():
    """_watch_silence for a caller that holds the claim; it logs instead of raising."""
    try:
        _watch_silence()
    except Exception:  # the watchdog must never stop the alerts or the worker
        logging.exception("BRIDGE SILENCE check failed")


def _release_alert_claim():
    try:
        os.unlink(ALERT_CLAIM)
    except OSError:
        pass


def _check_silence_at_start():
    """The silence check when a run starts, in its own thread; a claim held
    elsewhere means another worker is checking now."""
    if _claim_alert_state():
        try:
            _check_silence()
        finally:
            _release_alert_claim()


def _flush_alerts(refused_at=None, synced_tasks=None):
    """Advance the outage state under the claim, then deliver alerts oldest first.

    Apart from the marker's creation, every change to the outage state happens
    here, so parallel workers take turns instead of writing the same file or
    opening a second task.
    A worker that finds the claim held leaves its work to the holder or to the
    next cycle. Each event stays in its file until the channel accepts it.
    The refusal is alerted only once _outage_confirmed holds; an outage that
    synced again before that is closed with a log line.
    Last, under the same claim, _watch_silence checks how long no sync succeeded.
    """
    if not _claim_alert_state():
        return
    try:
        marker = _read_state(POLICY_REFUSED_MARKER)
        if marker.get("since") and refused_at:
            marker["refused_cycles"] = int(marker.get("refused_cycles", 1)) + 1
            marker["last_refused_at"] = refused_at
            _write_state(POLICY_REFUSED_MARKER, marker)
        if marker.get("since") and synced_tasks is not None:
            _close_outage(marker, synced_tasks)
        pending = sorted(glob.glob(glob.escape(POLICY_RECOVERED_PREFIX) + "*.json"))
        for path in pending + [POLICY_REFUSED_MARKER]:
            state = _read_state(path)
            if not state.get("since"):
                continue  # absent or unreadable
            if not _outage_confirmed(state):
                # Below the threshold an open outage waits for its next refusal,
                # and one that synced again is closed with a log line only.
                if path != POLICY_REFUSED_MARKER:
                    logging.info(
                        "BRIDGE ALERT not needed: policy refused %s cycle(s) "
                        "from %s to %s, synced again at %s: %s",
                        state.get("refused_cycles"),
                        state.get("since"),
                        state.get("last_refused_at"),
                        state.get("recovered_at"),
                        state.get("reason"),
                    )
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                continue
            if not state.get("refused_delivered"):
                if not _deliver_alert("refused", state):
                    continue  # its confirmation must not arrive first
                state["refused_delivered"] = True
                _write_state(path, state)
            if path != POLICY_REFUSED_MARKER and _deliver_alert("recovered", state):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        _check_silence()
    finally:
        _release_alert_claim()


def _record_policy_refusal(reason):
    """Open an outage at the first refusal; later refusals only count cycles."""
    now = _now()
    state = {
        "since": now,
        "last_refused_at": now,
        "refused_cycles": 1,
        "reason": reason,
        "refused_delivered": False,
    }
    opened = _write_state(POLICY_REFUSED_MARKER, state, exclusive=True)
    # Not opened: the outage already is, so this cycle is only counted.
    _flush_alerts(refused_at=None if opened else now)


def git_run(*args, cwd=None):
    """Run git command, return (success, output)."""
    try:
        if args and args[0] in ("fetch", "push", "pull"):
            if SERVER_DIR not in sys.path:
                sys.path.insert(0, SERVER_DIR)
            from bridge_policy import run_network_git

            r = run_network_git(cwd or BRIDGE_REPO, args[0], timeout=30)
            return r.returncode == 0, r.stdout.strip() + r.stderr.strip()
        kwargs = dict(
            cwd=cwd or BRIDGE_REPO,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        r = subprocess.run(["git"] + list(args), **kwargs)
        return r.returncode == 0, r.stdout.strip() + r.stderr.strip()
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, str(e)


def _pid_alive(pid):
    """Check if process is alive (Windows-safe).

    On Windows, os.kill(pid, 0) calls TerminateProcess — it KILLS instead of probing.
    Use OpenProcess with PROCESS_QUERY_LIMITED_INFORMATION instead.
    """
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return False
    else:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def fix_remote_ahead():
    """Handle simple remote-ahead cases without starting a rebase.

    Generated bridge exports are not good candidates for automatic rebase. If
    history diverged, fail closed and require explicit recovery.
    """
    ok, out = git_run("fetch", "origin", "main")
    if not ok:
        notify("warning", f"BRIDGE: fetch failed: {out[:200]}")
        return False

    ok_local, local = git_run("rev-parse", "HEAD")
    ok_remote, remote = git_run("rev-parse", "origin/main")
    ok_base, base = git_run("merge-base", "HEAD", "origin/main")
    if not (ok_local and ok_remote and ok_base):
        notify("warning", "BRIDGE: cannot inspect git graph; sync blocked")
        return False

    local = local.strip()
    remote = remote.strip()
    base = base.strip()
    if local != remote and base == local:
        ok, out = git_run("merge", "--ff-only", "origin/main")
        if not ok:
            notify("warning", f"BRIDGE: fast-forward failed: {out[:200]}")
            return False
    elif local != remote and base != remote:
        notify(
            "error",
            "BRIDGE: local and remote diverged; explicit recovery required",
        )
        return False

    ok, out = git_run("push", "origin", "main")
    if ok:
        notify("info", "BRIDGE: auto-resolved remote-ahead (ff + push)")
        return True
    notify("error", f"BRIDGE: push failed after rebase: {out[:200]}")
    return False


def preflight_git_check():
    """Ensure bridge repo is safe to sync without discarding user-managed files."""
    if SERVER_DIR not in sys.path:
        sys.path.insert(0, SERVER_DIR)
    try:
        from bridge_policy import authorize_bridge
        from db_utils import ensure_bridge_repo_ready

        authorize_bridge(BRIDGE_REPO)
    except Exception as exc:
        msg = f"cannot load bridge preflight helper: {exc}"
        logging.warning("Preflight blocked: %s", msg)
        return False, msg

    ok, msg = ensure_bridge_repo_ready(BRIDGE_REPO)
    if ok:
        return True, None

    logging.warning("Preflight blocked: %s", msg)
    return False, msg


def acquire_lock():
    """File lock with PID liveness check. Max 1 retry after clearing stale lock."""
    for _ in range(2):
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                with open(LOCK_FILE) as f:
                    pid = int(f.read().strip())
                if _pid_alive(pid):
                    # Process alive — check age as fallback (180s max)
                    age = time.time() - os.path.getmtime(LOCK_FILE)
                    if age > 180:
                        os.unlink(LOCK_FILE)
                        continue  # retry
                    return False  # process alive and lock fresh
                else:
                    os.unlink(LOCK_FILE)
                    continue  # retry — PID dead
            except (ValueError, OSError):
                try:
                    os.unlink(LOCK_FILE)
                except OSError:
                    return False
                continue
    return False


def release_lock():
    try:
        os.unlink(LOCK_FILE)
    except OSError:
        pass


def _read_fail_count():
    """Read failure counter from file."""
    try:
        if os.path.exists(FAIL_COUNTER):
            with open(FAIL_COUNTER) as f:
                return int(f.read().strip())
    except (OSError, ValueError):
        pass
    return 0


def _write_fail_count(count):
    """Write failure counter to file."""
    try:
        with open(FAIL_COUNTER, "w") as f:
            f.write(str(count))
    except OSError:
        pass


def _read_dirty_timestamp():
    """Return the latest known dirty timestamp, if any."""
    try:
        if os.path.exists(DIRTY_FLAG):
            with open(DIRTY_FLAG, encoding="utf-8") as f:
                return float(f.read().strip())
    except (OSError, ValueError):
        pass
    return None


def _call_tool(tool, **kwargs):
    fn = tool.fn
    if inspect.iscoroutinefunction(fn):
        return asyncio.run(fn(**kwargs))
    return fn(**kwargs)


def _parse_result(result):
    try:
        return json.loads(result) if isinstance(result, str) else result
    except (json.JSONDecodeError, TypeError):
        return {}


def _sync_block_message(result, default):
    """Return the block reason when the canonical worker refused to sync.

    Same rule as bridge_server.bridge_push: any ``blocked_by_*`` or ``*_failed``
    key set to True is a block. The former enumerated list missed
    ``blocked_by_task_export_conflict`` and ``generated_file_failed``, so a
    blocked export fell through to fix_remote_ahead(), whose no-op push then
    reported "synced 0 tasks OK" and deleted the dirty flag.
    """
    if not isinstance(result, dict):
        return None
    blocked = any(
        key.startswith("blocked_by_") or key.endswith("_failed")
        for key, value in result.items()
        if value is True
    )
    if not blocked:
        return None
    return str(result.get("error") or result.get("message") or default)


def main(progress_callback=None):
    """Run bridge pull + push cycle.

    Args:
        progress_callback: Optional callable(pct: int, label: str) for UI progress.
    """

    def _progress(pct, label):
        if progress_callback:
            try:
                progress_callback(pct, label)
            except Exception:
                pass  # UI callback failure must not break sync

    # The silence check also runs when a run starts, in a thread beside the sync: a
    # run that hangs, or that the scheduler stops at its time limit, never reaches
    # its alert pass at the end, and a slow alert channel must not hold the sync
    # back. The run waits for it before its own alert pass and before it returns.
    silence = threading.Thread(target=_check_silence_at_start)
    silence.start()

    # No persistent lock, repo recovery or DB-opening tool before authority.
    try:
        if SERVER_DIR not in sys.path:
            sys.path.insert(0, SERVER_DIR)
        from bridge_policy import authorize_bridge

        authorize_bridge(BRIDGE_REPO)
    except Exception as exc:
        notify("warning", f"BRIDGE: policy refused sync — {exc}")
        silence.join()
        _record_policy_refusal(str(exc))
        return

    fail_count = _read_fail_count()
    if fail_count >= MAX_FAILURES:
        logging.warning(
            "Auto-sync saw %d consecutive failures; retrying instead of disabling.",
            fail_count,
        )

    if not acquire_lock():
        logging.info("Skipped — another sync in progress")
        silence.join()
        return

    synced_tasks = None
    try:
        for cycle in range(1, MAX_DRAIN_CYCLES + 1):
            cycle_started_at = time.time()

            # Pre-flight: ensure bridge git repo is in clean state
            _progress(2, "Preflight check...")
            ok, msg = preflight_git_check()
            if not ok:
                notify("warning", f"BRIDGE: sync blocked — {msg}")
                return

            sys.path.insert(0, SERVER_DIR)
            from bridge_server import bridge_push

            # bridge_push owns the complete pull -> merge -> export -> push
            # pipeline. Calling bridge_pull first repeats the import/merge pass.
            _progress(5, "Pulling, merging, and pushing...")

            result_str = _call_tool(bridge_push, tag="shared")
            logging.info("bridge_push result: %s", result_str)

            # Parse result to check pushed_to_remote
            result = _parse_result(result_str)

            pushed = False
            tasks_count = result.get("tasks", 0) if isinstance(result, dict) else 0
            if isinstance(result, dict):
                pushed = bool(result.get("pushed_to_remote", False))
                block_msg = _sync_block_message(result, "bridge push blocked")
                if block_msg:
                    notify("warning", f"BRIDGE: sync blocked — {block_msg}")
                    return
                message = str(result.get("message", ""))
                if not pushed and (
                    result.get("skipped") is True
                    or (result.get("pushed") == 0 and message.startswith("No changes"))
                ):
                    pushed = True

            _progress(70, "Verifying push...")
            if not pushed:
                # Remote might be ahead — try auto-resolve
                logging.warning("pushed_to_remote=false, attempting auto-resolve")
                if fix_remote_ahead():
                    pushed = True
                else:
                    # Check if it was just "nothing to commit"
                    ok, status = git_run("status", "--porcelain")
                    if ok and not status:
                        # Working tree clean — maybe shared.json didn't change
                        ok, log = git_run("log", "--oneline", "origin/main..HEAD")
                        if ok and not log:
                            notify(
                                "info", f"BRIDGE: already in sync ({tasks_count} tasks)"
                            )
                            pushed = True

            _progress(90, "Finalizing...")
            if not pushed:
                fail_count += 1
                _write_fail_count(fail_count)
                notify(
                    "warning",
                    f"BRIDGE: sync incomplete — {tasks_count} tasks exported but push failed. Check bridge_sync.log",
                )
                break

            fail_count = 0
            _write_fail_count(0)
            dirty_after = _read_dirty_timestamp()
            if dirty_after is not None and dirty_after > cycle_started_at:
                logging.info(
                    "New writes arrived during sync; draining cycle %d/%d "
                    "(dirty %.3f > start %.3f)",
                    cycle,
                    MAX_DRAIN_CYCLES,
                    dirty_after,
                    cycle_started_at,
                )
                if cycle < MAX_DRAIN_CYCLES:
                    continue
                notify(
                    "warning",
                    "BRIDGE: new writes kept arriving during sync; pending changes remain dirty for the next trigger",
                )
                break

            with open(LAST_SYNC, "w") as f:
                f.write(str(time.time()))
            try:
                os.unlink(DIRTY_FLAG)
            except OSError:
                pass
            notify("info", f"BRIDGE: synced {tasks_count} tasks OK")
            synced_tasks = tasks_count
            break

    except Exception as e:
        _write_fail_count(fail_count + 1)
        notify("error", f"BRIDGE ERROR: {e}")
        logging.exception("bridge_push failed")
    finally:
        release_lock()
        silence.join()
        # After the lock: a slow alert channel must never hold up a sync.
        _flush_alerts(synced_tasks=synced_tasks)


if __name__ == "__main__":
    main()
