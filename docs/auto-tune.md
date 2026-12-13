# Closed-loop auto-tuning

`falcon_native_tune` closes the listening loop for agents without audio input. Instead of changing one
parameter, rendering, reading a diff and guessing the next move, the agent names the parameters that may
change and a measurable goal; the server renders, measures and moves the parameters itself, then reports
the best point it found with before/after numbers. Logic: `src/falcon_mcp/tune.py` (search),
`src/falcon_mcp/timbre_profile.py` (spectral envelope), tool: `src/falcon_mcp/tune_tools.py`.

## Goal

Any combination of:

| Goal | Meaning |
|---|---|
| `target` | `{feature: {min, max} \| {value, tolerance, weight}}`, exactly as in `falcon_match_target`. Applied to every probe. |
| `terms` | Words from `falcon_timbre_vocabulary` (`darker`, `warmer`, `punchier`, ...). Each probe's baseline render turns them into numeric targets (about one noticeable step plus hold features), as `falcon_timbre_vocabulary` does with a baseline. |
| `reference` | A single-note recording in the audio root. Its features become targets (`target_from_reference`, optionally limited by `features`), and its spectral envelope is matched as well (`profile_weight`, default 1). |

The spectral envelope is the level-normalized third-octave spectrum (31.5 Hz to 16 kHz) of three
segments: attack (first 120 ms after the onset), body (rest of the held note) and tail (400 ms after
note-off). Its distance is the mean absolute band difference in dB, weighted 0.25 / 0.6 / 0.15. The result
names the largest regions in words, for example `body 2 kHz-4 kHz: 6.1 dB below the reference`. Render the
probe at the reference's note: envelope and pitch features are not comparable across registers, and the
tool warns when a probe is more than 2 semitones away.

## Parameters

Up to 6 `{selector, name}` pairs of indexed numeric or boolean native parameters (browse with
`falcon_native_edit`). Narrow each range with `min`/`max` whenever you can: a smaller box needs fewer renders
and keeps the search away from extreme settings. Scale is automatic: positive ranges wider than 50x (cutoff,
times) are searched on a log scale. Booleans, integer ranges of at most 12 values, and parameters given
explicit `values` (for example `Waveform` with `[1, 4]`) are categorical: each value is tried once.

## Search

1. Baseline: the current values, rendered at every probe.
2. Categorical: each choice of each categorical parameter, keeping the best before moving on.
3. Sensitivity: every continuous parameter at a quarter of its normalized range below and above the current
   value. The result lists, per parameter, the loss at each side and the features it moved (in noticeable
   steps). Parameters that do not change the loss are dropped from the next phase.
4. Pattern search: coordinate moves in the last good direction first; after a full pass without improvement
   the step halves, down to 1/64 of the range.

It stops when every target is met (`goal_met`), the step is exhausted (`converged`), no parameter moves the
goal (`no_parameter_moves_the_goal`) or `max_renders` is reached (`budget`).

Loss per probe = target distance (falcon_match_target units) + spectral-envelope distance / 3 dB x
`profile_weight` + penalties: silent render 10, clipping that the baseline did not have 2, more clicks than
the baseline 1. The loss of a point is the mean over probes, so a setting that helps one note and hurts
another is not rewarded. Use 2-4 probes (low/high note, soft/hard velocity) when the instrument spans a
range.

## Result

- `changes` and, with `finish="restore"` (default), `apply_with_falcon_native_edit`: the best values as
  guarded edits against the originals. The session is left as found; `state.restored` must be true.
- `finish="keep_best"` leaves the best point written (`state.kept` shows the readback).
- `baseline` / `best`: per probe, met targets and unmet ones with numbers, and the spectral-envelope distance
  with its largest differences.
- `sensitivity`, `history` (last 60 points), `stop_reason`, `renders`, `next_steps`.

Runs as a background job like the sweeps: collect with `falcon_native_job_result`; after a failure every
original is written back and the same call with `resume_job_id` replays the saved points without
rendering them again.

## Limits

- Local search: it can stop in a local optimum, and it only reaches what the chosen parameters and structure
  can produce. When `best` still has large unmet rows or envelope differences, change structure (filter
  type, waveform, an extra layer) rather than adding renders.
- Single-note offline renders: chords, legato, mod wheel and long evolutions still need dedicated renders.
- The measured-closest point is not a perceptual verdict. Render the best point with a musical phrase for
  the role and ask the user to listen before accepting it.
- Renders are not perfectly repeatable for patches with free-running LFOs or random modulation; an
  improvement must exceed 0.01 loss to count.

## Live check

`scripts/smoke_tune.py` (owned host on Windows): builds a one-oscillator spec, renders a reference with
Waveform 1 and the filter at 900 Hz, moves the patch to Waveform 4 / 5000 Hz, and requires the tuner to
find Waveform 1 and a frequency within 1.6x of 900 Hz from the reference audio alone, with at least 50 %
loss improvement and a restored session; then a `terms=["darker"]` run with `finish="keep_best"`.
