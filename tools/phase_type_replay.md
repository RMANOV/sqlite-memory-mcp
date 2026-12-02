# Offline phase-type replay

Run from the repository checkout in a dedicated Python environment. The reference environment is Python 3.14.6 with NumPy 2.4.6 and SciPy 1.18.0. The MCP server uses its own dependencies.

```powershell
python -m pip install numpy==2.4.6 scipy==1.18.0
$env:OPENBLAS_NUM_THREADS = '1'
$env:OMP_NUM_THREADS = '1'
python -B tools/phase_type_replay.py --input tools/phase_type_synthetic.json.gz --result phase_type_result.json
python -B -m unittest discover -s tests -p test_phase_type_replay.py
```

The Python entry point `run_replay(input_path, result_path)` returns the same report it writes. Input can be plain JSON or gzip-compressed JSON of the same format. The frozen fixture contains the original accepted synthetic JSON bytes. Check `input_sha256` against `a0b9d80ff0518e525f0fa7e438fc2f49e7bdf61f05eef47b4ac44e0f2f37be2d`, the digest of the uncompressed input. The output path's parent must exist.

The four scenarios each contain 150 ordered, disjoint episodes. Each scenario supplies a fixed calendar of repeating five-unit bins, simulation truth and an episode list. Episodes specify their ID, absolute start, relative snapshot, optional outage and A/B events with episode-local IDs and occurrence and arrival times. Repeated identical records count once. Conflicting records and violations of the declared arrival bound fail the run. The report hashes the calendar content to identify its version.

The evaluation uses the first 100 episodes for fitting and the remaining 50 for scoring. The fixture evaluates at time 90 and reports an earlier observation at time 87, one declared arrival bound before evaluation. The complete prefix ends at time 87 during evaluation and time 84 in the earlier observation, or at the first outage boundary if it occurs sooner. Empty observed time contributes to the likelihood. The report includes held-out likelihood, time-rescaling KS, the paired whole-episode interval and both zero-cascade controls. The data and decisions are synthetic. Elapsed and CPU time cover the replay computation, and peak RSS is the process high-water mark.
