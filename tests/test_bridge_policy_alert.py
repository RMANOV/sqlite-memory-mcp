"""Policy outage alerts: one at the first refusal, silence while refusals repeat,
one confirmation after the first successful sync."""

import json
import sys
import types
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

import bridge_policy

ROOT = Path(__file__).resolve().parent.parent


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
    return module


@pytest.fixture
def channel(tmp_path, monkeypatch):
    """A channel command that appends every alert payload to a JSON-lines file."""
    out = tmp_path / "alerts.jsonl"
    script = tmp_path / "record_alert.py"
    script.write_text(
        "import sys\n"
        "data = sys.stdin.buffer.read().decode('utf-8')\n"
        "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
        "    f.write(data + '\\n')\n",
        encoding="utf-8",
    )
    config = tmp_path / "bridge-alert.json"
    config.write_text(
        json.dumps({"argv": [sys.executable, str(script), str(out)]}), encoding="utf-8"
    )
    monkeypatch.setenv("SQLITE_MEMORY_BRIDGE_ALERT", str(config))
    return out


def _alerts(out):
    if not out.exists():
        return []
    return [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]


def _refuse(monkeypatch):
    def deny(repo):
        raise bridge_policy.BridgePolicyError("missing or invalid global policy: test")

    monkeypatch.setattr(bridge_policy, "authorize_bridge", deny)


def _allow(monkeypatch):
    monkeypatch.setattr(
        bridge_policy, "authorize_bridge", lambda repo: {"mode": "trusted_device"}
    )


def test_one_alert_per_outage_and_one_confirmation(worker, channel, monkeypatch):
    _refuse(monkeypatch)
    for _ in range(3):
        worker.main()
    alerts = _alerts(channel)
    assert [a["event"] for a in alerts] == ["refused"]
    assert "missing or invalid global policy" in alerts[0]["reason"]
    marker = Path(worker.POLICY_REFUSED_MARKER)
    assert json.loads(marker.read_text(encoding="utf-8"))["refused_cycles"] == 3

    _allow(monkeypatch)
    worker.main()
    worker.main()
    alerts = _alerts(channel)
    assert [a["event"] for a in alerts] == ["refused", "recovered"]
    assert alerts[1]["refused_cycles"] == 3 and alerts[1]["tasks"] == 7
    assert not marker.exists()

    _refuse(monkeypatch)
    worker.main()
    assert [a["event"] for a in _alerts(channel)] == ["refused", "recovered", "refused"]


def test_normal_sync_sends_nothing(worker, channel, monkeypatch):
    _allow(monkeypatch)
    worker.main()
    worker.main()
    assert _alerts(channel) == []
    assert not Path(worker.POLICY_REFUSED_MARKER).exists()


def test_without_channel_alert_is_logged_once(worker, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("SQLITE_MEMORY_BRIDGE_ALERT", str(tmp_path / "absent.json"))
    _refuse(monkeypatch)
    with caplog.at_level("INFO"):
        worker.main()
        worker.main()
    logged = [
        r.getMessage()
        for r in caplog.records
        if "no channel configured" in r.getMessage()
    ]
    assert len(logged) == 1 and logged[0].startswith("BRIDGE ALERT refused")

    _allow(monkeypatch)
    worker.main()
    assert not Path(worker.POLICY_REFUSED_MARKER).exists()


def test_failing_channel_never_breaks_the_worker(worker, tmp_path, monkeypatch, caplog):
    config = tmp_path / "bridge-alert.json"
    config.write_text(
        json.dumps({"argv": [sys.executable, "-c", "raise SystemExit(3)"]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("SQLITE_MEMORY_BRIDGE_ALERT", str(config))
    _refuse(monkeypatch)
    with caplog.at_level("INFO"):
        worker.main()
    assert any("channel exited 3" in r.getMessage() for r in caplog.records)

    _allow(monkeypatch)
    worker.main()
    assert Path(worker.LAST_SYNC).exists(), "a failing channel must not stop the sync"
    assert not Path(worker.POLICY_REFUSED_MARKER).exists()
