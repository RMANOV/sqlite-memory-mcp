"""Policy outage alerts: one once two refused cycles lie 25 minutes or more apart,
silence while refusals repeat, one confirmation after the first successful sync,
only a log line for an outage that syncs again sooner, and every alert retried
until the channel accepts it. The silence watchdog: one task once 90 awake
minutes pass without a sync, closed by the next sync, checked in a thread beside
the sync when a run starts as well as after its alert pass."""

import json
import os
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

import bridge_policy

ROOT = Path(__file__).resolve().parent.parent
CLICKUP_SENDER = ROOT / "hooks" / "bridge_alert_clickup.py"
ASSIGNEE = 123456  # synthetic user id; the fake ClickUp accepts any
START = time.mktime(time.strptime("2026-12-03T05:00:00", "%Y-%m-%dT%H:%M:%S"))


class _Tool:
    def __init__(self, fn):
        self.fn = fn


@pytest.fixture
def worker(tmp_path, monkeypatch):
    spec = spec_from_file_location(
        "bridge_hook_worker_alert_test", ROOT / "hooks" / "bridge_sync_worker.py"
    )
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in (
        "LOCK_FILE",
        "LAST_SYNC",
        "DIRTY_FLAG",
        "NOTIFY_FILE",
        "FAIL_COUNTER",
        "POLICY_REFUSED_MARKER",
        "POLICY_RECOVERED_PREFIX",
        "ALERT_CLAIM",
        "SILENCE_STATE",
    ):
        setattr(module, name, str(tmp_path / name.lower()))
    module.SERVER_DIR = str(tmp_path)
    monkeypatch.setattr(module, "acquire_lock", lambda: True)
    monkeypatch.setattr(module, "release_lock", lambda: None)
    monkeypatch.setattr(module, "preflight_git_check", lambda: (True, None))
    monkeypatch.setattr(module, "notify", lambda level, msg: None)
    pushed = json.dumps({"pushed": True, "pushed_to_remote": True, "tasks": 7})
    monkeypatch.setitem(
        sys.modules,
        "bridge_server",
        types.SimpleNamespace(bridge_push=_Tool(lambda tag="shared": pushed)),
    )
    module.pending = lambda: sorted(tmp_path.glob("policy_recovered_prefix*.json"))
    module.clock = START
    module._now = lambda: time.strftime(
        module.TIME_FORMAT, time.localtime(module.clock)
    )
    return module


def _run_at(worker, minutes, seconds=0):
    """One worker cycle at the given time after the first one."""
    worker.clock = START + minutes * 60 + seconds
    worker.main()


def _use_channel(tmp_path, monkeypatch, argv):
    config = tmp_path / "bridge-alert.json"
    config.write_text(json.dumps({"argv": argv}), encoding="utf-8")
    monkeypatch.setenv("SQLITE_MEMORY_BRIDGE_ALERT", str(config))


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    """A channel that records each alert and fails while the file `down` exists,
    for every event or only for the event named in it."""
    out, down = tmp_path / "alerts.jsonl", tmp_path / "down"
    script = tmp_path / "record_alert.py"
    script.write_text(
        "import json, os, sys\n"
        "data = sys.stdin.buffer.read().decode('utf-8')\n"
        "if os.path.exists(sys.argv[2]):\n"
        "    blocked = open(sys.argv[2], encoding='utf-8').read().strip()\n"
        "    if blocked in ('', json.loads(data)['event']):\n"
        "        sys.exit(5)\n"
        "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
        "    f.write(data + '\\n')\n",
        encoding="utf-8",
    )
    _use_channel(
        tmp_path, monkeypatch, [sys.executable, str(script), str(out), str(down)]
    )
    return types.SimpleNamespace(out=out, down=down)


def _alerts(recorder):
    if not recorder.out.exists():
        return []
    lines = recorder.out.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _events(recorder):
    return [alert["event"] for alert in _alerts(recorder)]


def _refuse(monkeypatch):
    def deny(repo):
        raise bridge_policy.BridgePolicyError("missing or invalid global policy: test")

    monkeypatch.setattr(bridge_policy, "authorize_bridge", deny)


def _allow(monkeypatch):
    monkeypatch.setattr(
        bridge_policy, "authorize_bridge", lambda repo: {"mode": "trusted_device"}
    )


def test_one_alert_per_outage_and_one_confirmation(worker, recorder, monkeypatch):
    _refuse(monkeypatch)
    for minutes in (0, 30, 60):
        _run_at(worker, minutes)
    assert _events(recorder) == ["refused"]
    assert "missing or invalid global policy" in _alerts(recorder)[0]["reason"]
    marker = Path(worker.POLICY_REFUSED_MARKER)
    assert json.loads(marker.read_text(encoding="utf-8"))["refused_cycles"] == 3

    _allow(monkeypatch)
    _run_at(worker, 90)
    _run_at(worker, 120)
    assert _events(recorder) == ["refused", "recovered"]
    recovered = _alerts(recorder)[1]
    assert recovered["refused_cycles"] == 3 and recovered["tasks"] == 7
    assert not marker.exists() and worker.pending() == []

    _refuse(monkeypatch)
    _run_at(worker, 150)
    _run_at(worker, 180)
    assert _events(recorder) == ["refused", "recovered", "refused"]


def test_normal_sync_sends_nothing(worker, recorder, monkeypatch):
    _allow(monkeypatch)
    worker.main()
    worker.main()
    assert _events(recorder) == []
    assert not Path(worker.POLICY_REFUSED_MARKER).exists() and worker.pending() == []


def test_single_refused_cycle_is_only_logged(worker, recorder, monkeypatch, caplog):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _allow(monkeypatch)
    with caplog.at_level("INFO"):
        _run_at(worker, 30)
    assert _events(recorder) == []
    assert not Path(worker.POLICY_REFUSED_MARKER).exists() and worker.pending() == []
    logged = [r.getMessage() for r in caplog.records]
    assert sum(m.startswith("BRIDGE ALERT not needed") for m in logged) == 1


@pytest.mark.parametrize(
    "second, alerts", [((24, 59), []), ((25, 0), ["refused"])], ids=["24m59s", "25m00s"]
)
def test_alert_waits_25_minutes_from_the_first_refusal(
    worker, recorder, monkeypatch, second, alerts
):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, *second)
    assert _events(recorder) == alerts


def test_sync_between_two_refusals_starts_a_new_outage(worker, recorder, monkeypatch):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _allow(monkeypatch)
    _run_at(worker, 10)
    _refuse(monkeypatch)
    _run_at(worker, 30)  # 30 minutes after the first refusal, but a new outage
    _run_at(worker, 54, 59)
    assert _events(recorder) == []
    _run_at(worker, 55)
    assert _events(recorder) == ["refused"]
    assert _alerts(recorder)[0]["since"].endswith("T05:30:00")


def test_without_channel_alert_is_logged_once(worker, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SQLITE_MEMORY_BRIDGE_ALERT", str(tmp_path / "absent.json"))
    _refuse(monkeypatch)
    with caplog.at_level("INFO"):
        for minutes in (0, 30, 60):
            _run_at(worker, minutes)
    logged = [r.getMessage() for r in caplog.records]
    assert sum("no channel configured" in m for m in logged) == 1
    assert any(m.startswith("BRIDGE ALERT refused") for m in logged)

    _allow(monkeypatch)
    _run_at(worker, 90)
    assert not Path(worker.POLICY_REFUSED_MARKER).exists() and worker.pending() == []


def test_rejected_alerts_are_retried_until_accepted(worker, recorder, monkeypatch):
    recorder.down.touch()
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, 30)
    assert _events(recorder) == []
    recorder.down.unlink()
    _run_at(worker, 60)
    _run_at(worker, 90)
    assert _events(recorder) == ["refused"]

    recorder.down.touch()
    _allow(monkeypatch)
    _run_at(worker, 120)
    _run_at(worker, 150)
    assert Path(worker.LAST_SYNC).exists(), "a failing channel must not stop the sync"
    assert _events(recorder) == ["refused"] and len(worker.pending()) == 1
    recorder.down.unlink()
    _run_at(worker, 180)
    _run_at(worker, 210)
    assert _events(recorder) == ["refused", "recovered"] and worker.pending() == []


def test_refusal_never_delivered_is_sent_before_its_confirmation(
    worker, recorder, monkeypatch
):
    recorder.down.write_text("refused", encoding="utf-8")  # confirmations pass
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, 30)
    _allow(monkeypatch)
    _run_at(worker, 60)
    assert _events(recorder) == []
    recorder.down.unlink()
    _run_at(worker, 90)
    assert _events(recorder) == ["refused", "recovered"]


def test_refusal_counted_after_recovery_does_not_reopen_the_outage(worker, recorder):
    """A refusal that found the marker may reach the claim only after a recovery
    removed it; counting it must not leave a marker without a start time."""
    worker._flush_alerts(refused_at="2026-12-02T10:00:00")
    assert not Path(worker.POLICY_REFUSED_MARKER).exists()
    assert _events(recorder) == []


def test_unreadable_outage_times_alert_rather_than_stay_silent(worker, recorder):
    state = {"since": "?", "last_refused_at": "?", "refused_cycles": 2, "reason": "x"}
    Path(worker.POLICY_REFUSED_MARKER).write_text(json.dumps(state), encoding="utf-8")
    worker._flush_alerts()
    assert _events(recorder) == ["refused"]


def test_task_opened_below_the_threshold_still_gets_its_confirmation(
    worker, recorder, monkeypatch
):
    """The earlier code delivered the refusal at the first refused cycle."""
    state = {
        "since": "2026-12-03T05:00:00",
        "last_refused_at": "2026-12-03T05:00:00",
        "refused_cycles": 1,
        "reason": "x",
        "refused_delivered": True,
    }
    Path(worker.POLICY_REFUSED_MARKER).write_text(json.dumps(state), encoding="utf-8")
    _allow(monkeypatch)
    _run_at(worker, 10)
    assert _events(recorder) == ["recovered"]
    assert not Path(worker.POLICY_REFUSED_MARKER).exists() and worker.pending() == []


def _worker_process(worker, tmp_path, script, *args):
    """Run `script` in a new Python process on the worker's state files."""
    path = tmp_path / "worker_process.py"
    path.write_text(script, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(path),
            str(ROOT / "hooks" / "bridge_sync_worker.py"),
            worker.POLICY_REFUSED_MARKER,
            worker.ALERT_CLAIM,
            worker.POLICY_RECOVERED_PREFIX,
            *args,
        ],
        capture_output=True,
        timeout=60,
    )


# A restarted worker: a new process records one refusal at the given time. It
# delivers and logs, so its log goes nowhere instead of the real bridge log.
RESTARTED_WORKER = """
import logging, sys
from importlib.util import module_from_spec, spec_from_file_location

logging.getLogger().addHandler(logging.NullHandler())
source, marker, claim, prefix, now = sys.argv[1:6]
spec = spec_from_file_location("restarted_bridge_worker", source)
module = module_from_spec(spec)
spec.loader.exec_module(module)
module.POLICY_REFUSED_MARKER, module.ALERT_CLAIM = marker, claim
module.POLICY_RECOVERED_PREFIX = prefix
module._now = lambda: now
module._record_policy_refusal("missing or invalid global policy: test")
"""


def test_pending_threshold_survives_a_worker_restart(
    worker, recorder, monkeypatch, tmp_path
):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    later = time.strftime(worker.TIME_FORMAT, time.localtime(START + 25 * 60))
    run = _worker_process(worker, tmp_path, RESTARTED_WORKER, later)
    assert run.returncode == 0, run.stderr.decode("utf-8", "replace")
    assert _events(recorder) == ["refused"]
    _run_at(worker, 30)  # counted, not sent again
    _allow(monkeypatch)
    _run_at(worker, 60)
    assert _events(recorder) == ["refused", "recovered"]
    assert _alerts(recorder)[1]["refused_cycles"] == 3


# Runs the worker in its own process and kills it (os._exit, no cleanup) inside
# the Nth state-file write, after part of the JSON has reached the disk.
KILLED_WORKER = """
import json, os, sys, types
from importlib.util import module_from_spec, spec_from_file_location

source, marker, claim, prefix, kill_at = sys.argv[1:6]
spec = spec_from_file_location("killed_bridge_worker", source)
module = module_from_spec(spec)
spec.loader.exec_module(module)
module.POLICY_REFUSED_MARKER, module.ALERT_CLAIM = marker, claim
module.POLICY_RECOVERED_PREFIX = prefix
calls = []


def dump(obj, f, **kwargs):
    calls.append(obj)
    if len(calls) < int(kill_at):
        return json.dump(obj, f, **kwargs)
    f.write(json.dumps(obj, **kwargs)[:20])
    f.flush()
    os._exit(9)


module.json = types.SimpleNamespace(
    dump=dump,
    dumps=json.dumps,
    load=json.load,
    loads=json.loads,
    JSONDecodeError=json.JSONDecodeError,
)
module._record_policy_refusal("missing or invalid global policy: test")
"""


def _kill_worker_while_writing(worker, tmp_path, kill_at):
    run = _worker_process(worker, tmp_path, KILLED_WORKER, str(kill_at))
    assert run.returncode == 9, run.stderr.decode("utf-8", "replace")


def test_stop_while_opening_an_outage_still_alerts_once(
    worker, recorder, monkeypatch, tmp_path
):
    _kill_worker_while_writing(worker, tmp_path, kill_at=1)
    assert not Path(worker.POLICY_REFUSED_MARKER).exists(), "no half marker"
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, 30)
    assert _events(recorder) == ["refused"]


def test_stop_while_counting_a_refusal_keeps_the_outage(
    worker, recorder, monkeypatch, tmp_path
):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _kill_worker_while_writing(worker, tmp_path, kill_at=2)  # dies in the count
    claim = Path(worker.ALERT_CLAIM)
    assert claim.exists(), "the stopped worker held the claim"
    expired = time.time() - worker.ALERT_CLAIM_STALE_SECONDS - 1
    os.utime(claim, (expired, expired))
    _run_at(worker, 30)
    _allow(monkeypatch)
    _run_at(worker, 60)
    assert _events(recorder) == ["refused", "recovered"]
    assert _alerts(recorder)[1]["refused_cycles"] == 2 and worker.pending() == []


class FakeClickUp:
    """Just enough of the ClickUp v2 API, with an outage switch and a lost response."""

    def __init__(self):
        self.tasks, self.comments = [], []
        self.down = False
        self.drop_next_create = False
        self.list_delay = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, code, body):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                size = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(size) or b"{}")

            def do_GET(self):
                if fake.down:
                    return self._reply(503, {"err": "unavailable"})
                if self.path.endswith("/comment"):
                    task_id = self.path.split("/")[-2]
                    own = [c for c in fake.comments if c["task"] == task_id]
                    return self._reply(200, {"comments": own})
                time.sleep(fake.list_delay)
                self._reply(200, {"tasks": list(fake.tasks), "last_page": True})

            def do_POST(self):
                if fake.down:
                    return self._reply(503, {"err": "unavailable"})
                body = self._body()
                if self.path.endswith("/comment"):
                    task_id = self.path.split("/")[-2]
                    fake.comments.append(
                        {"task": task_id, "comment_text": body["comment_text"]}
                    )
                    return self._reply(200, {"id": len(fake.comments)})
                task = {
                    "id": f"t{len(fake.tasks) + 1}",
                    "name": body["name"],
                    "assignees": body["assignees"],
                    "priority": body["priority"],
                    "status": {"status": "to do", "type": "open"},
                }
                fake.tasks.append(task)
                if fake.drop_next_create:
                    fake.drop_next_create = False
                    self.close_connection = True
                    return  # the task exists, but the client never sees a response
                self._reply(200, task)

            def do_PUT(self):
                if fake.down:
                    return self._reply(503, {"err": "unavailable"})
                body = self._body()
                task_id = self.path.split("/")[-1]
                for task in fake.tasks:
                    if task["id"] == task_id:
                        task["status"] = {"status": body["status"], "type": "closed"}
                self._reply(200, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v2"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def clickup(tmp_path, monkeypatch):
    fake = FakeClickUp()
    monkeypatch.setenv("CLICKUP_API_BASE", fake.base)
    monkeypatch.setenv("CLICKUP_API_TOKEN", "test-token")
    _use_channel(
        tmp_path,
        monkeypatch,
        [
            sys.executable,
            str(CLICKUP_SENDER),
            "--list",
            "L1",
            "--assignee",
            str(ASSIGNEE),
        ],
    )
    yield fake
    fake.close()


def test_clickup_lost_create_response_still_yields_one_task(
    worker, clickup, monkeypatch
):
    clickup.drop_next_create = True
    _refuse(monkeypatch)
    _run_at(worker, 0)
    assert clickup.tasks == [], "a single refused cycle opens no task"
    _run_at(worker, 30)
    assert len(clickup.tasks) == 1
    marker = json.loads(Path(worker.POLICY_REFUSED_MARKER).read_text(encoding="utf-8"))
    assert marker["refused_delivered"] is False, "a lost response must stay pending"
    _run_at(worker, 60)
    _run_at(worker, 90)
    assert len(clickup.tasks) == 1
    task = clickup.tasks[0]
    assert task["name"].startswith("Мостът спря на ")
    assert task["assignees"] == [ASSIGNEE] and task["priority"] == 1


def test_parallel_workers_open_one_clickup_task(worker, clickup, monkeypatch):
    """Every write starts a worker during an outage; two delivering the same alert
    at once must not both miss the task in the list and both create it."""
    clickup.down = True
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, 30)  # the alert is due but not yet delivered
    clickup.down = False
    clickup.list_delay = 1.0
    workers = [threading.Thread(target=worker._flush_alerts) for _ in range(2)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
    assert len(clickup.tasks) == 1


def test_clickup_down_at_recovery_closes_the_same_task_later(
    worker, clickup, monkeypatch
):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _run_at(worker, 30)
    assert [t["status"]["type"] for t in clickup.tasks] == ["open"]

    clickup.down = True
    _allow(monkeypatch)
    _run_at(worker, 60)
    assert Path(worker.LAST_SYNC).exists()
    assert [t["status"]["type"] for t in clickup.tasks] == ["open"]
    assert len(worker.pending()) == 1

    clickup.down = False
    _run_at(worker, 90)
    _run_at(worker, 120)
    assert len(clickup.tasks) == 1
    assert clickup.tasks[0]["status"] == {"status": "complete", "type": "closed"}
    assert len(clickup.comments) == 1 and worker.pending() == []


def _block(worker, monkeypatch):
    """Every cycle stops at the preflight, as with a blocked bridge repo."""
    monkeypatch.setattr(worker, "preflight_git_check", lambda: (False, "test block"))


def _unblock(worker, monkeypatch):
    monkeypatch.setattr(worker, "preflight_git_check", lambda: (True, None))


def _kinds(recorder):
    return [(alert["event"], alert.get("kind")) for alert in _alerts(recorder)]


def test_silence_alerts_after_90_awake_minutes_and_closes_on_sync(
    worker, recorder, monkeypatch
):
    _allow(monkeypatch)
    _run_at(worker, 0)
    last_sync = float(Path(worker.LAST_SYNC).read_text(encoding="utf-8"))
    _block(worker, monkeypatch)
    for minutes in (30, 60, 89):
        _run_at(worker, minutes)
    assert _events(recorder) == []
    _run_at(worker, 90)
    assert _kinds(recorder) == [("refused", "silence")]
    alert = _alerts(recorder)[0]
    assert alert["since"] == time.strftime(
        worker.TIME_FORMAT, time.localtime(last_sync)
    )
    assert "bridge_sync.log" in alert["text"]
    _run_at(worker, 120)
    assert _events(recorder) == ["refused"]

    _unblock(worker, monkeypatch)
    _run_at(worker, 150)
    _run_at(worker, 180)
    assert _kinds(recorder) == [("refused", "silence"), ("recovered", "silence")]


def test_sleep_restarts_the_quiet_time(worker, recorder, monkeypatch):
    _allow(monkeypatch)
    _run_at(worker, 0)
    _block(worker, monkeypatch)
    _run_at(worker, 30)
    woke = 30 + 8 * 60  # the first cycle after eight hours asleep
    for minutes in (woke, woke + 30, woke + 60, woke + 89):
        _run_at(worker, minutes)
    assert _events(recorder) == []
    _run_at(worker, woke + 90)
    assert _kinds(recorder) == [("refused", "silence")]


def test_confirmed_policy_outage_keeps_its_own_task(worker, recorder, monkeypatch):
    _refuse(monkeypatch)
    for minutes in range(0, 181, 30):
        _run_at(worker, minutes)
    _allow(monkeypatch)
    _run_at(worker, 210)
    assert _kinds(recorder) == [("refused", None), ("recovered", None)]


def test_unconfirmed_refusal_does_not_hide_a_blocked_bridge(
    worker, recorder, monkeypatch
):
    _refuse(monkeypatch)
    _run_at(worker, 0)
    _allow(monkeypatch)
    _block(worker, monkeypatch)
    for minutes in (30, 60, 90):
        _run_at(worker, minutes)
    assert _kinds(recorder) == [("refused", "silence")]


def test_rejected_silence_alert_is_retried_and_never_closed_first(
    worker, recorder, monkeypatch
):
    recorder.down.write_text("refused", encoding="utf-8")  # confirmations pass
    _allow(monkeypatch)
    _run_at(worker, 0)
    _block(worker, monkeypatch)
    for minutes in (30, 60, 90, 120):
        _run_at(worker, minutes)
    _unblock(worker, monkeypatch)
    _run_at(worker, 150)
    assert _events(recorder) == [], "no confirmation before its alert"
    recorder.down.unlink()
    _run_at(worker, 180)
    _run_at(worker, 210)
    assert _kinds(recorder) == [("refused", "silence"), ("recovered", "silence")]
    assert _alerts(recorder)[1]["recovered_at"].endswith("T07:30:00")


def test_failing_silence_check_never_stops_the_worker(
    worker, recorder, monkeypatch, caplog
):
    def broken():
        raise RuntimeError("test failure")

    monkeypatch.setattr(worker, "_watch_silence", broken)
    _allow(monkeypatch)
    with caplog.at_level("INFO"):
        _run_at(worker, 0)
    assert Path(worker.LAST_SYNC).exists() and not Path(worker.ALERT_CLAIM).exists()
    logged = [r.getMessage() for r in caplog.records]
    assert "BRIDGE SILENCE check failed" in logged


def test_runs_that_never_reach_their_end_open_one_task_and_close_it(
    worker, clickup, monkeypatch
):
    """Runs that hang, or that the scheduler stops at its time limit, never reach
    their alert pass; the check when each run starts opens one task, and the first
    sync closes it."""
    _allow(monkeypatch)
    _run_at(worker, 0)
    monkeypatch.setattr(worker, "_flush_alerts", lambda **kwargs: None)
    _block(worker, monkeypatch)
    for minutes in (30, 60, 89):
        _run_at(worker, minutes)
    assert clickup.tasks == []
    for minutes in (90, 120):
        _run_at(worker, minutes)
    assert [t["status"]["type"] for t in clickup.tasks] == ["open"]
    _unblock(worker, monkeypatch)
    for minutes in (150, 180):  # the run that syncs stops before its alert pass too
        _run_at(worker, minutes)
    assert len(clickup.tasks) == 1 and len(clickup.comments) == 1
    assert clickup.tasks[0]["status"] == {"status": "complete", "type": "closed"}
    assert not Path(worker.ALERT_CLAIM).exists()


def test_clickup_silence_task_opens_once_and_closes(worker, clickup, monkeypatch):
    _allow(monkeypatch)
    _run_at(worker, 0)
    _block(worker, monkeypatch)
    for minutes in (30, 60, 90, 120):
        _run_at(worker, minutes)
    assert [t["status"]["type"] for t in clickup.tasks] == ["open"]
    assert clickup.tasks[0]["name"].startswith("Мостът спря на ")
    _unblock(worker, monkeypatch)
    _run_at(worker, 150)
    assert len(clickup.tasks) == 1 and len(clickup.comments) == 1
    assert clickup.tasks[0]["status"] == {"status": "complete", "type": "closed"}


def _ninety_quiet_minutes(worker, monkeypatch):
    """Runs at 0, 30 and 60 minutes: one sync, then blocked; 90 is due next."""
    _allow(monkeypatch)
    _run_at(worker, 0)
    _block(worker, monkeypatch)
    for minutes in (30, 60):
        _run_at(worker, minutes)


def test_slow_clickup_never_holds_the_sync_back(worker, clickup, monkeypatch):
    """The start check sends beside the sync: the sync starts while ClickUp is still
    answering, and the run's own alert pass opens no second task."""
    _ninety_quiet_minutes(worker, monkeypatch)
    clickup.list_delay = 2.0
    tasks_at_sync_start = []

    def preflight():
        tasks_at_sync_start.append(len(clickup.tasks))
        return False, "test block"

    monkeypatch.setattr(worker, "preflight_git_check", preflight)
    _run_at(worker, 90)
    assert tasks_at_sync_start == [0], "the sync started while ClickUp was answering"
    assert [t["status"]["type"] for t in clickup.tasks] == ["open"]


def test_refusal_is_counted_while_the_start_check_sends(worker, recorder, monkeypatch):
    """A refused run waits for its start check, so a slow alert that holds the
    claim never costs the count of this refusal."""
    _ninety_quiet_minutes(worker, monkeypatch)
    _refuse(monkeypatch)
    _run_at(worker, 80)  # opens the policy outage; still unconfirmed at 90
    sending = threading.Event()

    def slow_channel(event, state):
        sending.set()
        time.sleep(1)  # the claim stays held while the run is refused
        return True

    def deny(repo):
        sending.wait(5)
        raise bridge_policy.BridgePolicyError("missing or invalid global policy: test")

    monkeypatch.setattr(worker, "_deliver_alert", slow_channel)
    monkeypatch.setattr(bridge_policy, "authorize_bridge", deny)
    _run_at(worker, 90)
    marker = json.loads(Path(worker.POLICY_REFUSED_MARKER).read_text(encoding="utf-8"))
    assert marker["refused_cycles"] == 2


def test_sync_during_a_slow_alert_still_gets_its_own_alert_pass(
    worker, recorder, monkeypatch
):
    """A sync that ends while the start check is still sending waits for it, so the
    run's own alert pass still sees the sync and confirms the recovery."""
    _ninety_quiet_minutes(worker, monkeypatch)
    sending, synced, sent = threading.Event(), threading.Event(), []

    def slow_channel(event, state):
        sending.set()
        synced.wait(5)
        time.sleep(0.5)  # the claim is still held when the sync has ended
        sent.append(event)
        return True

    def preflight():
        sending.wait(5)  # the start check has read the last sync before this one
        return True, None

    monkeypatch.setattr(worker, "_deliver_alert", slow_channel)
    monkeypatch.setattr(worker, "preflight_git_check", preflight)
    monkeypatch.setattr(worker, "notify", lambda level, msg: synced.set())
    _run_at(worker, 90)
    assert sent == ["refused", "recovered"]


def test_skipped_run_finishes_its_silence_check_before_it_returns(
    worker, recorder, monkeypatch
):
    _ninety_quiet_minutes(worker, monkeypatch)
    sent = []

    def slow_channel(event, state):
        time.sleep(0.5)
        sent.append(event)
        return True

    monkeypatch.setattr(worker, "_deliver_alert", slow_channel)
    monkeypatch.setattr(worker, "acquire_lock", lambda: False)  # another sync runs
    _run_at(worker, 90)
    assert sent == ["refused"]
