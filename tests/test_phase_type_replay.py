"""Focused acceptance tests for the optional offline replay."""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

try:
    from tools import phase_type_replay as replay
except ModuleNotFoundError as error:
    if error.name not in {"numpy", "scipy"}:
        raise
    raise unittest.SkipTest(
        "Phase-type replay requires the offline NumPy and SciPy dependencies"
    ) from error

FIXTURE = Path(__file__).resolve().parents[1] / "tools" / "phase_type_synthetic.json.gz"
FROZEN_SHA256 = "a0b9d80ff0518e525f0fa7e438fc2f49e7bdf61f05eef47b4ac44e0f2f37be2d"


def episode(events, missing=None):
    return {"id": 0, "start": 0, "snapshot": 12, "missing": missing, "events": events}


def event(event_id, kind, event_at, recorded_at):
    return {
        "id": event_id,
        "kind": kind,
        "event_at": event_at,
        "recorded_at": recorded_at,
    }


class PhaseTypeReplayTests(unittest.TestCase):
    def test_compensator_against_quadrature(self):
        observed = replay.observe(
            episode([event(1, "A", 1, 1), event(2, "B", 6, 6)]), [0.5, 2]
        )
        weights = replay.np.array([0.11, 0.07, 0.02, 0.03, 0.01, 0.12, 0.22, 0.15])
        checked = replay.compensator_check(observed, weights)
        self.assertAlmostEqual(observed.mass[0], 5 * 0.5 + 4 * 2)
        self.assertGreater(checked["quadrature"], weights[0] * observed.mass[0])
        self.assertLessEqual(checked["relative_error"], 1e-6)

    def test_outage_truncates_prefix(self):
        raw = episode([event(1, "B", 7, None), event(2, "A", 8, 8)], missing=[7, 8])
        observed = replay.observe(raw, [1])
        self.assertEqual(observed.stop, 7)
        self.assertEqual(observed.history.tolist(), [])
        self.assertEqual(observed.target.tolist(), [])
        self.assertEqual(observed.mass.tolist(), [7, 0, 0, 0, 0, 0, 0, 0])

    def test_arrival_watermark_and_unique_event_ids(self):
        late = event(2, "B", 7, 10)
        raw = episode([event(1, "A", 5, 5), late, dict(late), event(3, "B", 10, 10)])
        old = replay.observe(raw, [1], snapshot=9)
        new = replay.observe(raw, [1])
        self.assertEqual((old.stop, new.stop), (6, 9))
        self.assertEqual(old.history.tolist(), [5])
        self.assertEqual(new.history.tolist(), [5, 7])
        self.assertEqual(new.target.tolist(), [7])
        self.assertEqual(new.duplicate_events, 1)
        raw["events"].append(event(2, "A", 7, 10))
        with self.assertRaisesRegex(ValueError, "conflicting event ID 2"):
            replay.observe(raw, [1])
        with self.assertRaisesRegex(ValueError, "declared recording delay"):
            replay.observe(episode([event(4, "B", 5, 9)]), [1])

    def test_delayed_lift_and_common_calendar_null(self):
        with TemporaryDirectory() as directory:
            result_path = Path(directory) / "result.json"
            summary = io.StringIO()
            with redirect_stdout(summary):
                replay.main(["--input", str(FIXTURE), "--result", str(result_path)])
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(summary.getvalue())["decision"], result["decision"]
            )

        self.assertEqual(result["input_sha256"], FROZEN_SHA256)
        self.assertEqual(result["decision"]["verdict"], "UP")
        self.assertLessEqual(result["decision"]["max_compensator_relative_error"], 1e-6)
        cases = result["cases"]
        self.assertEqual(len(cases), 4)
        for case in cases.values():
            observed = case["observation"]
            self.assertEqual(
                (observed["training_episodes"], observed["held_out_episodes"]),
                (100, 50),
            )
            self.assertEqual(observed["train_end_absolute"], 9000)
            self.assertEqual(observed["held_out_start_absolute"], 9000)
            self.assertEqual(observed["snapshots"]["earlier"]["as_of_range"], [87, 87])
            self.assertEqual(
                observed["snapshots"]["evaluation"]["as_of_range"], [90, 90]
            )
            self.assertLess(
                observed["snapshots"]["earlier"]["scored_events_ab"],
                observed["scored_events_ab"],
            )
            self.assertRegex(observed["calendar_version"], r"^[0-9a-f]{64}$")
            self.assertEqual(len(case["held_out_episode_target_events"]), 50)
            self.assertGreater(observed["observed_empty_target_bins"], 0)
            for model in case["models"].values():
                self.assertEqual(model["rescaled_gaps"], case["held_out_target_events"])
                self.assertGreaterEqual(model["ks_statistic"], 0)
                self.assertLessEqual(model["ks_statistic"], 1)

        delayed = cases["delayed_erlang"]
        self.assertEqual(delayed["held_out_target_events"], 2428)
        self.assertGreaterEqual(delayed["msx_gain_vs_hawkes_nats_per_event"], 0.01)
        self.assertGreater(
            delayed["msx_gain_vs_hawkes_paired_episode_bootstrap_95"][0], 0
        )
        self.assertLessEqual(delayed["absolute_mode_error"], 1)
        controls = result["decision"]["null_controls"]
        self.assertEqual(
            set(controls), {"independent_seasonal", "null_shared_schedule"}
        )
        for control in controls.values():
            self.assertFalse(control["false_cascade"])
            self.assertLessEqual(
                max(control["msx_cascade_weight"], control["hawkes_cascade_weight"]),
                0.10,
            )
            self.assertLessEqual(control["msx_gain_vs_poisson_nats_per_event"], 0.01)
