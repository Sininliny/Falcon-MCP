---
read_when: When a sound goal (numbers, sound words or a reference recording) needs several parameters adjusted, or one-change-at-a-time iteration is not converging.
---

# Closed-loop auto-tuning (falcon_native_tune)

Use this instead of hand iteration once you know which parameters could reach the goal. It needs an owned
native session (`falcon_native_host`, `falcon_native_file` load).

## Call

1. Browse with `falcon_native_edit` and pick 1-6 parameters that plausibly move the goal (filter `Freq`,
   envelope times, oscillator `Waveform`, mix levels). Give each a narrow `min`/`max`; give enums such as
   `Waveform` explicit `values`.
2. State the goal: `target` (as for `falcon_match_target`), `terms` (vocabulary words) and/or `reference`
   (a single-note recording, with `expected_note`, `note_on_seconds`, `note_off_seconds`). Combine a
   reference with a `target` row to weight what matters most.
3. Choose probes: the reference's note for reference matching; 2-4 notes/velocities across the range for
   a playable instrument. `max_renders` counts points x probes (default 40).
4. If the call returns `status: "running"`, call `falcon_native_job_result(job_id)` until done. Do not
   edit the session meanwhile.

## Read the result

- `loss.baseline` -> `loss.best` and `stop_reason`. `goal_met` or `converged` with a small loss is a
  candidate; `no_parameter_moves_the_goal` means pick other parameters.
- `best[].targets.unmet` and `best[].spectral_envelope.largest_differences` say what is still off, in
  numbers and frequency regions. Large remaining differences usually need a structural change, not more
  renders.
- `sensitivity` tells what each parameter did; record useful findings with `falcon_param_calibrate`.
- `state.restored` must be true (default `finish="restore"`). Apply `apply_with_falcon_native_edit` when
  you accept the point, or rerun with `finish="keep_best"`.

## Before you report

Render the best point with the role's test phrase (`falcon_native_render` / `falcon_native_perform`),
check `falcon_listen` findings, and give the user the before/after numbers. The best point is the
measured-closest among those tried, not proof that it sounds right; ask the user to listen.
