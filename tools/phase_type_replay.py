"""Replay a frozen synthetic phase-type benchmark and write a local JSON report."""

import argparse
import gzip
import hashlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import scipy
from scipy.integrate import quad
from scipy.optimize import minimize
from scipy.special import gammainc
from scipy.stats import gamma, kstest

THREAD_ENVIRONMENT = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "BLIS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
CASE_NAMES = (
    "independent_seasonal",
    "simple_exponential",
    "delayed_erlang",
    "null_shared_schedule",
)
EPISODES = 150
TRAIN_EPISODES = 100
STEP = 5.0
MAX_LAG = 3.0
REL_TOL = 1e-6
MIN_GAIN = 0.01
MAX_MODE_ERROR = 1.0
NULL_MAX_WEIGHT = 0.10
BOOTSTRAP_DRAWS = 800

EXPONENTIALS = ((1, 0.35), (1, 0.8), (1, 1.3), (1, 2.4))
MIXTURE = EXPONENTIALS + ((3, 0.84), (5, 1.0), (7, 1.12))


def exposure(t, schedule):
    durations = np.clip(
        np.asarray(t)[..., None] - np.arange(len(schedule)) * STEP, 0, STEP
    )
    return durations @ schedule


@dataclass
class Episode:
    episode_id: int
    snapshot: float
    stop: float
    events: list[dict]
    duplicate_events: int
    schedule: np.ndarray
    target: np.ndarray
    history: np.ndarray
    design: np.ndarray
    cumulative: np.ndarray
    mass: np.ndarray


def unique_events(episode, max_lag):
    by_id = {}
    for event in episode["events"]:
        event_id = event["id"]
        previous = by_id.get(event_id)
        if previous is not None:
            if previous != event:
                raise ValueError(
                    f"episode {episode['id']}: conflicting event ID {event_id}"
                )
            continue

        occurred = event["event_at"]
        arrived = event["recorded_at"]
        if event["kind"] not in {"A", "B"} or not 0 <= occurred < episode["snapshot"]:
            raise ValueError(f"episode {episode['id']}: invalid event {event_id}")
        missing = episode["missing"]
        if arrived is None:
            if missing is None or not missing[0] <= occurred < missing[1]:
                raise ValueError(
                    f"episode {episode['id']}: event {event_id} is unrecorded outside an outage"
                )
        elif not occurred <= arrived <= occurred + max_lag:
            raise ValueError(
                f"episode {episode['id']}: event {event_id} violates the declared recording delay"
            )
        by_id[event_id] = event
    return sorted(by_id.values(), key=lambda event: event["event_at"])


def visible_prefix(episode, events, snapshot, max_lag):
    missing = episode["missing"]
    watermark = max(0.0, snapshot - max_lag)
    stop = min(watermark, missing[0]) if missing else watermark
    # Keep only the arrived, fully observable prefix. This view never reads the parent IDs.
    visible = [
        event
        for event in events
        if event["recorded_at"] is not None
        and event["recorded_at"] <= snapshot
        and event["event_at"] < stop
    ]
    return stop, visible


def observe(episode, base_schedule, *, snapshot=None, max_lag=MAX_LAG):
    snapshot = episode["snapshot"] if snapshot is None else snapshot
    events = unique_events(episode, max_lag)
    stop, visible = visible_prefix(episode, events, snapshot, max_lag)
    schedule = np.resize(base_schedule, math.ceil(episode["snapshot"] / STEP))
    history = np.array([event["event_at"] for event in visible], dtype=float)
    target = np.array(
        [event["event_at"] for event in visible if event["kind"] == "B"], dtype=float
    )
    knots = np.append(target, stop)
    lags = knots[:, None] - history
    positive = lags > 0
    nonnegative_lags = np.maximum(lags, 0)
    baseline = schedule[(target / STEP).astype(int)]
    design = [baseline]
    cumulative = [exposure(knots, schedule)]
    for shape, rate in MIXTURE:
        scaled = rate * nonnegative_lags
        density = (
            rate * np.exp(-scaled) * scaled ** (shape - 1) / math.factorial(shape - 1)
        )
        design.append(np.sum(np.where(positive[:-1], density[:-1], 0), axis=1))
        cumulative.append(np.sum(gammainc(shape, scaled), axis=1))
    cumulative = np.column_stack(cumulative)
    return Episode(
        episode["id"],
        snapshot,
        stop,
        events,
        len(episode["events"]) - len(events),
        schedule,
        target,
        history,
        np.column_stack(design),
        cumulative[:-1],
        cumulative[-1],
    )


def observation_report(case, episodes, max_lag):
    raw_episodes = case["episodes"]
    scored_count = sum(len(episode.history) for episode in episodes)
    empty_bins = 0
    total_bins = 0
    empty_bins_by_split = {"train": 0, "held_out": 0}
    for index, episode in enumerate(episodes):
        edges = np.arange(0.0, episode.stop, 2.0)
        counts, _ = np.histogram(episode.target, bins=np.append(edges, episode.stop))
        empty_count = int(np.count_nonzero(counts == 0))
        total_bins += len(counts)
        empty_bins += empty_count
        split = "train" if index < TRAIN_EPISODES else "held_out"
        empty_bins_by_split[split] += empty_count
    delayed_available_scored = 0
    missing_events = 0
    pending_events = 0
    available_unscored = 0
    earlier_snapshots, earlier_stops = [], []
    earlier_events = 0
    for raw, episode in zip(raw_episodes, episodes):
        earlier = max(0.0, episode.snapshot - max_lag)
        earlier_stop, earlier_visible = visible_prefix(
            raw, episode.events, earlier, max_lag
        )
        earlier_snapshots.append(earlier)
        earlier_stops.append(earlier_stop)
        earlier_events += len(earlier_visible)
        for event in episode.events:
            occurred = event["event_at"]
            arrived = event["recorded_at"]
            if arrived is None:
                missing_events += 1
            elif arrived > episode.snapshot:
                pending_events += 1
            elif occurred >= episode.stop:
                available_unscored += 1
            elif arrived > occurred:
                delayed_available_scored += 1
    evaluation_snapshots = [episode.snapshot for episode in episodes]
    evaluation_stops = [episode.stop for episode in episodes]
    calendar = json.dumps(
        [STEP, case["a_schedule"], case["b_schedule"]], separators=(",", ":")
    )
    last_train = raw_episodes[TRAIN_EPISODES - 1]
    return {
        "generated_events_ab": sum(len(episode.events) for episode in episodes),
        "duplicate_records_ab": sum(episode.duplicate_events for episode in episodes),
        "scored_events_ab": scored_count,
        "observed_target_bins": total_bins,
        "observed_empty_target_bins": empty_bins,
        "observed_empty_target_bins_by_split": empty_bins_by_split,
        "missing_episodes": sum(raw["missing"] is not None for raw in raw_episodes),
        "missing_events_ab": missing_events,
        "arrived_late_but_available_in_scored_prefix_ab": delayed_available_scored,
        "pending_at_watermark_snapshot_ab": pending_events,
        "available_outside_scored_prefix_ab": available_unscored,
        "training_episodes": TRAIN_EPISODES,
        "held_out_episodes": len(episodes) - TRAIN_EPISODES,
        "train_end_absolute": last_train["start"] + last_train["snapshot"],
        "held_out_start_absolute": raw_episodes[TRAIN_EPISODES]["start"],
        "calendar_version": hashlib.sha256(calendar.encode("utf-8")).hexdigest(),
        "snapshots": {
            "earlier": {
                "as_of_range": [min(earlier_snapshots), max(earlier_snapshots)],
                "complete_prefix_end_range": [min(earlier_stops), max(earlier_stops)],
                "scored_events_ab": earlier_events,
            },
            "evaluation": {
                "as_of_range": [min(evaluation_snapshots), max(evaluation_snapshots)],
                "complete_prefix_end_range": [
                    min(evaluation_stops),
                    max(evaluation_stops),
                ],
                "scored_events_ab": scored_count,
            },
        },
    }


def fit_linear_intensity(design, mass, columns):
    matrix = design[:, columns]
    normalizer = len(matrix)
    initial = np.zeros(len(columns))
    initial[0] = normalizer / mass[0]
    if len(columns) == 1:
        weights = initial
        loss = float(initial @ mass[list(columns)] - np.log(matrix @ initial).sum())
    else:
        total = mass[list(columns)]

        def loss_and_jacobian(weights):
            rates = matrix @ weights
            loss = weights @ total - np.log(rates).sum()
            return loss / normalizer, (total - matrix.T @ (1 / rates)) / normalizer

        fit = minimize(
            loss_and_jacobian,
            initial,
            jac=True,
            method="SLSQP",
            bounds=[(1e-7, None)] + [(0, 0.97)] * (len(columns) - 1),
            constraints={
                "type": "ineq",
                "fun": lambda values: 0.97 - np.sum(values[1:]),
                "jac": lambda _values: np.array([0] + [-1] * (len(columns) - 1)),
            },
            options={"ftol": 1e-11, "maxiter": 120},
        )
        if not fit.success:
            raise RuntimeError(
                f"Intensity fitting failed for columns {columns}: {fit.message}"
            )
        weights = fit.x
        loss = float(fit.fun * normalizer)
    full_weights = np.zeros(design.shape[1])
    full_weights[list(columns)] = weights
    return loss, full_weights


def renewal_inputs(episodes):
    gaps = [np.diff(np.append(0.0, episode.cumulative[:, 0])) for episode in episodes]
    tails = np.array(
        [
            episode.mass[0] - (episode.cumulative[-1, 0] if len(episode.target) else 0)
            for episode in episodes
        ]
    )
    log_jacobian = [float(np.log(episode.design[:, 0]).sum()) for episode in episodes]
    return gaps, tails, log_jacobian


def fit_renewal(train, poisson_weight):
    gaps, tails, _ = renewal_inputs(train)
    pooled_gaps = np.concatenate(gaps)

    def objective(parameters):
        shape, rate = parameters
        return -(
            gamma.logpdf(pooled_gaps, shape, scale=1 / rate).sum()
            + gamma.logsf(tails, shape, scale=1 / rate).sum()
        ) / len(pooled_gaps)

    fit = minimize(
        objective,
        [1.0, poisson_weight],
        method="L-BFGS-B",
        bounds=[(0.35, 4), (0.005, 3)],
    )
    if not fit.success:
        raise RuntimeError(f"Renewal fitting failed: {fit.message}")
    return fit.x


def score_intensity(episodes, weights):
    episode_ll = []
    residuals = []
    for episode in episodes:
        episode_ll.append(
            float(np.log(episode.design @ weights).sum() - episode.mass @ weights)
        )
        residuals.append(np.diff(np.append(0, episode.cumulative @ weights)))
    return episode_ll, np.concatenate(residuals)


def score_renewal(episodes, parameters):
    shape, rate = parameters
    gaps, tails, log_jacobian = renewal_inputs(episodes)
    episode_ll = [
        float(gamma.logpdf(values, shape, scale=1 / rate).sum() + log_jacobian[index])
        for index, values in enumerate(gaps)
    ]
    episode_ll = np.array(episode_ll) + gamma.logsf(tails, shape, scale=1 / rate)
    residuals = -gamma.logsf(np.concatenate(gaps), shape, scale=1 / rate)
    return episode_ll.tolist(), residuals


def model_metrics(episode_ll, residuals, event_count):
    ks = kstest(residuals, "expon")
    return {
        "held_out_loglik_per_event": sum(episode_ll) / event_count,
        "ks_statistic": float(ks.statistic),
        "ks_p_value_descriptive": float(ks.pvalue),
        "rescaled_gaps": len(residuals),
        "held_out_episode_loglik": episode_ll,
    }


def compensator_check(episode, weights):
    # Integrate the fitted intensity directly. The analytic path uses gamma CDFs.
    active = [
        (shape, rate, weight)
        for (shape, rate), weight in zip(MIXTURE, weights[1:])
        if weight > 0
    ]

    def direct_intensity(t):
        value = weights[0] * episode.schedule[int(t // STEP)]
        for event_at in episode.history:
            lag = t - event_at
            if lag > 0:
                value += sum(
                    weight
                    * rate**shape
                    * lag ** (shape - 1)
                    * math.exp(-rate * lag)
                    / math.factorial(shape - 1)
                    for shape, rate, weight in active
                )
        return value

    boundaries = np.unique(
        np.concatenate((np.arange(STEP, episode.stop, STEP), episode.history))
    )
    direct, estimate = quad(
        direct_intensity,
        0,
        episode.stop,
        points=boundaries,
        epsabs=1e-10,
        epsrel=1e-10,
        limit=max(200, 3 * len(boundaries)),
    )
    analytic = float(episode.mass @ weights)
    return {
        "episode": episode.episode_id,
        "stop": episode.stop,
        "analytic": analytic,
        "quadrature": direct,
        "quadrature_error_estimate": estimate,
        "relative_error": abs(analytic - direct) / abs(direct)
        if direct
        else abs(analytic),
    }


def paired_gain_interval(deltas, counts, rng):
    draws = rng.integers(len(counts), size=(BOOTSTRAP_DRAWS, len(counts)))
    totals = counts[draws].sum(axis=1)
    gains = deltas[draws[totals > 0]].sum(axis=1) / totals[totals > 0]
    return np.quantile(gains, (0.025, 0.975)).tolist()


def kernel_mode(weights):
    if weights[1:].sum() <= 1e-10:
        return None
    lag = np.linspace(0, 30, 6001)
    density = np.zeros_like(lag)
    for (shape, rate), weight in zip(MIXTURE, weights[1:]):
        density += (
            weight
            * rate**shape
            * lag ** (shape - 1)
            * np.exp(-rate * lag)
            / math.factorial(shape - 1)
        )
    return float(lag[np.argmax(density)])


def assess_case(case, rng, max_lag):
    episodes = [
        observe(episode, case["b_schedule"], max_lag=max_lag)
        for episode in case["episodes"]
    ]
    train = episodes[:TRAIN_EPISODES]
    held_out = episodes[TRAIN_EPISODES:]
    design = np.concatenate([episode.design for episode in train])
    mass = np.sum([episode.mass for episode in train], axis=0)
    event_counts = np.array([len(episode.target) for episode in held_out])
    event_count = int(event_counts.sum())
    if not len(design) or not event_count:
        raise ValueError(
            "a scenario needs observed B events in both train and held-out episodes"
        )
    train_poisson, poisson = fit_linear_intensity(design, mass, (0,))
    simple = [
        (loss, index, weights)
        for index in range(1, len(EXPONENTIALS) + 1)
        for loss, weights in [fit_linear_intensity(design, mass, (0, index))]
    ]
    train_hawkes, selected_index, hawkes = min(
        simple, key=lambda candidate: candidate[0]
    )
    train_mix, mixture = fit_linear_intensity(
        design, mass, tuple(range(design.shape[1]))
    )
    renewal = fit_renewal(train, poisson[0])
    models = {
        name: {
            **model_metrics(*score_intensity(held_out, weights), event_count),
            "fitted_weights": weights.tolist(),
            "train_loglik": -loss,
        }
        for name, loss, weights in (
            ("seasonal_poisson", train_poisson, poisson),
            ("simple_hawkes", train_hawkes, hawkes),
            ("msx", train_mix, mixture),
        )
    }
    models["seasonal_renewal"] = {
        **model_metrics(*score_renewal(held_out, renewal), event_count),
        "fitted_shape": float(renewal[0]),
        "fitted_rate": float(renewal[1]),
    }
    hawkes_deltas = (
        np.array(models["msx"]["held_out_episode_loglik"])
        - models["simple_hawkes"]["held_out_episode_loglik"]
    )
    gain_vs_poisson = (
        models["msx"]["held_out_loglik_per_event"]
        - models["seasonal_poisson"]["held_out_loglik_per_event"]
    )
    true_kernel = case["truth"]["kernel"]
    true_mode = (true_kernel[0] - 1) / true_kernel[1] if true_kernel else None
    fitted_mode = kernel_mode(mixture)
    checks = {}
    evaluation_raw = case["episodes"][TRAIN_EPISODES:]
    clean = next(
        (
            episode
            for raw, episode in zip(evaluation_raw, held_out)
            if raw["missing"] is None
        ),
        None,
    )
    outage = next(
        (
            episode
            for episode in held_out
            if episode.stop < max(0, episode.snapshot - max_lag)
        ),
        None,
    )
    if clean is not None:
        checks["hawkes_fitted_clean_episode"] = compensator_check(clean, hawkes)
    if outage is not None:
        checks["msx_fitted_before_missing_interval"] = compensator_check(
            outage, mixture
        )
    return {
        "observation": observation_report(case, episodes, max_lag),
        "train_target_events": len(design),
        "held_out_target_events": event_count,
        "held_out_episode_target_events": event_counts.tolist(),
        "models": models,
        "selected_hawkes_rate": EXPONENTIALS[selected_index - 1][1],
        "msx_gain_vs_hawkes_nats_per_event": float(hawkes_deltas.sum() / event_count),
        "msx_gain_vs_hawkes_paired_episode_bootstrap_95": paired_gain_interval(
            hawkes_deltas, event_counts, rng
        ),
        "msx_gain_vs_poisson_nats_per_event": gain_vs_poisson,
        "msx_cascade_weight": float(mixture[1:].sum()),
        "hawkes_cascade_weight": float(hawkes[1:].sum()),
        "true_mode": true_mode,
        "msx_recovered_mode": fitted_mode,
        "absolute_mode_error": abs(true_mode - fitted_mode)
        if true_mode is not None and fitted_mode is not None
        else None,
        "compensator_checks": checks,
    }


def peak_rss_bytes():
    if os.name != "nt":
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024

    import ctypes
    from ctypes import wintypes

    class ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("page_fault_count", wintypes.DWORD),
            ("peak_working_set_size", ctypes.c_size_t),
            ("working_set_size", ctypes.c_size_t),
            ("quota_peak_paged_pool_usage", ctypes.c_size_t),
            ("quota_paged_pool_usage", ctypes.c_size_t),
            ("quota_peak_nonpaged_pool_usage", ctypes.c_size_t),
            ("quota_nonpaged_pool_usage", ctypes.c_size_t),
            ("pagefile_usage", ctypes.c_size_t),
            ("peak_pagefile_usage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(ProcessMemoryCounters),
        wintypes.DWORD,
    )
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(
        kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(counters.peak_working_set_size)


def evaluate(cases, reference_error):
    relative_error = max(
        [reference_error]
        + [
            check["relative_error"]
            for case in cases.values()
            for check in case["compensator_checks"].values()
        ]
    )
    nulls = {}
    for name in ("independent_seasonal", "null_shared_schedule"):
        result = cases[name]
        nulls[name] = {
            "false_cascade": max(
                result["msx_cascade_weight"], result["hawkes_cascade_weight"]
            )
            > NULL_MAX_WEIGHT
            or result["msx_gain_vs_poisson_nats_per_event"] > MIN_GAIN,
            "msx_cascade_weight": result["msx_cascade_weight"],
            "hawkes_cascade_weight": result["hawkes_cascade_weight"],
            "msx_gain_vs_poisson_nats_per_event": result[
                "msx_gain_vs_poisson_nats_per_event"
            ],
        }
    delayed = cases["delayed_erlang"]
    delayed_win = (
        delayed["msx_gain_vs_hawkes_nats_per_event"] >= MIN_GAIN
        and delayed["msx_gain_vs_hawkes_paired_episode_bootstrap_95"][0] > 0
    )
    correct_delay = (
        delayed["absolute_mode_error"] is not None
        and delayed["absolute_mode_error"] <= MAX_MODE_ERROR
    )
    compensator_pass = math.isfinite(relative_error) and relative_error <= REL_TOL
    null_pass = not any(control["false_cascade"] for control in nulls.values())
    if not compensator_pass or not null_pass:
        verdict = "DO NOT USE"
    elif delayed_win and correct_delay:
        verdict = "UP"
    else:
        verdict = "WATCH"
    return {
        "verdict": verdict,
        "predeclared_thresholds": {
            "delayed_gain_nats_per_event": MIN_GAIN,
            "delayed_paired_95_ci_lower_exclusive": 0,
            "absolute_delay_error": MAX_MODE_ERROR,
            "null_cascade_weight": NULL_MAX_WEIGHT,
            "null_gain_nats_per_event": MIN_GAIN,
            "compensator_relative_error": REL_TOL,
        },
        "delayed_win": delayed_win,
        "correct_delay": correct_delay,
        "compensator_pass": compensator_pass,
        "max_compensator_relative_error": relative_error,
        "null_pass": null_pass,
        "null_controls": nulls,
    }


def read_input(input_path):
    raw = input_path.read_bytes()
    if raw.startswith(b"\x1f\x8b"):
        raw = gzip.decompress(raw)
    data = json.loads(raw)
    if data["schedule_step"] != STEP or data["training_episodes"] != TRAIN_EPISODES:
        raise ValueError(
            f"expected calendar step {STEP} and {TRAIN_EPISODES} training episodes"
        )
    max_lag = data["max_recording_delay"]
    if not math.isfinite(max_lag) or max_lag < 0:
        raise ValueError("max_recording_delay must be finite and nonnegative")
    if set(data["cases"]) != set(CASE_NAMES):
        raise ValueError(
            f"expected the four synthetic scenarios: {', '.join(CASE_NAMES)}"
        )

    for name in CASE_NAMES:
        case = data["cases"][name]
        if len(case["episodes"]) != EPISODES:
            raise ValueError(f"{name}: expected {EPISODES} episodes")
        for schedule in (case["a_schedule"], case["b_schedule"]):
            if not schedule or any(
                not math.isfinite(rate) or rate <= 0 for rate in schedule
            ):
                raise ValueError(f"{name}: expected a positive finite calendar")
        ids = set()
        last_end = -math.inf
        for episode in case["episodes"]:
            episode_id = episode["id"]
            start, snapshot = episode["start"], episode["snapshot"]
            if episode_id in ids or not math.isfinite(start) or start < last_end:
                raise ValueError(
                    f"{name}: episodes must have unique IDs and ordered disjoint intervals"
                )
            if not math.isfinite(snapshot) or snapshot <= max_lag:
                raise ValueError(
                    f"{name}/{episode_id}: snapshot must be later than the delay bound"
                )
            missing = episode["missing"]
            if missing is not None and not 0 <= missing[0] < missing[1] <= snapshot:
                raise ValueError(
                    f"{name}/{episode_id}: outage lies outside the observation interval"
                )
            ids.add(episode_id)
            last_end = start + snapshot
    return data, hashlib.sha256(raw).hexdigest()


def write_result(result_path, result):
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=result_path.parent,
            delete=False,
        ) as file:
            temporary_path = Path(file.name)
            json.dump(result, file, indent=2, allow_nan=False)
            file.write("\n")
        temporary_path.replace(result_path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def run_replay(input_path: Path, result_path: Path) -> dict:
    """Score the local input and return the report also written to result_path."""
    if input_path.resolve() == result_path.resolve():
        raise ValueError("--result must differ from --input")
    start_wall = time.perf_counter()
    start_cpu = time.process_time()
    data, input_sha256 = read_input(input_path)
    rng = np.random.default_rng(data["seed"] + 1)
    max_lag = data["max_recording_delay"]
    results = {
        name: assess_case(data["cases"][name], rng, max_lag) for name in CASE_NAMES
    }
    delayed = data["cases"]["delayed_erlang"]
    episode = observe(
        delayed["episodes"][TRAIN_EPISODES + 1], delayed["b_schedule"], max_lag=max_lag
    )
    reference_weights = np.array([0.11, 0.07, 0.02, 0.03, 0.01, 0.12, 0.22, 0.15])
    reference = compensator_check(episode, reference_weights)
    result = {
        "input_sha256": input_sha256,
        "units": data["units"],
        "max_recording_delay": max_lag,
        "schedule_step": STEP,
        "fixed_kernel_basis_shape_rate": [list(basis) for basis in MIXTURE],
        "cases": results,
        "compensator_all_basis_nonzero_reference": {
            "weights": reference_weights.tolist(),
            **reference,
        },
        "decision": evaluate(results, reference["relative_error"]),
        "resources": {
            "wall_seconds": time.perf_counter() - start_wall,
            "process_cpu_seconds": time.process_time() - start_cpu,
            "peak_rss_bytes": peak_rss_bytes(),
            "thread_environment": {
                name: os.environ.get(name) for name in THREAD_ENVIRONMENT
            },
            "python": sys.version.split()[0],
            "numpy": np.__version__,
            "scipy": scipy.__version__,
        },
    }
    write_result(result_path, result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input", type=Path, required=True, help="local JSON or gzip-compressed JSON"
    )
    parser.add_argument(
        "--result", type=Path, required=True, help="local JSON report path"
    )
    args = parser.parse_args(argv)
    try:
        result = run_replay(args.input, args.result)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    print(
        json.dumps(
            {key: result[key] for key in ("input_sha256", "decision", "resources")},
            allow_nan=False,
        )
    )


if __name__ == "__main__":
    main()
