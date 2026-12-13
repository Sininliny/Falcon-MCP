"""falcon_native_tune: closed-loop multi-parameter search toward a measured goal in the OWNED VST3 session."""

from __future__ import annotations

import asyncio
import math
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt

from . import listen, timbre_profile, tune
from .audio import read_audio
from .jobs import DEFAULT_WAIT_SECONDS, JOB_ID_PATTERN, MAX_WAIT_SECONDS, jobs_for
from .listen_tools import TargetSpec
from .sound_design import vocabulary_targets
from .stem_tools import read_nodes
from .sweep_tools import START_SECONDS, _cast, _render

WRITE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}
Session = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
Note = Annotated[int, Field(ge=0, le=127)]
Seconds = Annotated[float, Field(ge=0, le=30)]
MAX_PARAMS = 6
MAX_HISTORY_ROWS = 60


class TuneParam(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    selector: str = Field(min_length=1, max_length=1024)
    name: str = Field(min_length=1, max_length=128)
    min: float | None = None
    max: float | None = None
    scale: Literal["auto", "linear", "log"] = "auto"
    categorical: bool | None = None
    values: Annotated[list[StrictInt | StrictFloat], Field(min_length=2, max_length=tune.MAX_CATEGORICAL)] | None = None


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Note = 60
    velocity: int = Field(default=100, ge=1, le=127)


class ReferenceGoal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    path: str = Field(min_length=1, max_length=1024)
    expected_note: Note | None = None
    note_on_seconds: Seconds | None = None
    note_off_seconds: Seconds | None = None
    features: Annotated[list[str], Field(max_length=24)] | None = None
    profile_weight: float = Field(default=1.0, ge=0, le=10)


def _same(raw: str, value, kind: str) -> bool:
    if isinstance(value, bool) or kind in {"bool", "boolean"}:
        return (str(raw).strip().lower() in {"1", "true"}) == (value is True or value in {1, "1", "true", "True"})
    current = _cast(raw, kind)
    return math.isclose(float(current), float(value), rel_tol=1e-6, abs_tol=1e-9)


def _rows(features: dict, target: dict) -> dict:
    """Met targets by name only; unmet ones with their numbers, worst first."""
    evaluation = listen.evaluate_features(features, target)
    met = [r["feature"] for r in evaluation["features"] if r["status"] == "ok"]
    unmet = [{k: r.get(k) for k in ("feature", "actual", "min", "max", "status")}
             for r in evaluation["features"] if r["status"] != "ok"]
    return {"met": met, "unmet": unmet}


def register_tune(mcp, config, audit, host):
    jobs = jobs_for(host, config, audit)

    @mcp.tool(annotations=WRITE)
    async def falcon_native_tune(
        session_id: Session,
        parameters: Annotated[list[TuneParam], Field(min_length=1, max_length=MAX_PARAMS)],
        target: dict[str, TargetSpec] | None = None,
        terms: Annotated[list[str], Field(min_length=1, max_length=6)] | None = None,
        reference: ReferenceGoal | None = None,
        probes: Annotated[list[Probe], Field(min_length=1, max_length=4)] | None = None,
        channel: Annotated[int, Field(ge=1, le=16)] = 1,
        hold_seconds: Annotated[float, Field(ge=0.1, le=8)] = 1.0,
        tail_seconds: Annotated[float, Field(ge=0.5, le=8)] = 1.0,
        sample_rate: Annotated[int, Field(ge=44100, le=96000)] = 48000,
        max_renders: Annotated[int, Field(ge=4, le=160)] = 40,
        finish: Literal["restore", "keep_best"] = "restore",
        wait_seconds: Annotated[float, Field(ge=0, le=MAX_WAIT_SECONDS)] = DEFAULT_WAIT_SECONDS,
        render_timeout_seconds: Annotated[float, Field(ge=10, le=1800)] | None = None,
        resume_job_id: Annotated[str, Field(pattern=JOB_ID_PATTERN)] | None = None,
    ) -> dict[str, Any]:
        """Search up to 6 native parameters together until renders measure closest to a goal (closed loop).

        Goal (combine freely): target {feature: {min,max}|{value,tolerance,weight}} as in falcon_match_target;
        terms from falcon_timbre_vocabulary (brighter, warmer, punchier...; turned into targets relative to the
        baseline render of each probe); reference = a single-note audio file (audio root) whose features become
        targets and whose third-octave spectral envelope (attack/body/tail, level-normalized) is matched too.
        parameters: {selector, name} of indexed numeric/bool params (read them with falcon_native_edit first),
        optional min/max to narrow the search (recommended), scale auto|linear|log (auto = log for positive
        ranges wider than 50x, e.g. cutoff/times), categorical or explicit values for enums such as Waveform
        (every value is tried once). probes: up to 4 note/velocity pairs, each rendered per point (default C4
        vel 100); the loss is their mean, so a change that only helps one note is not rewarded.
        Steps: baseline -> categorical choices -> sensitivity (each parameter at +/- a quarter of its range,
        reported per parameter) -> pattern search, halving the step. Loss = target distance + profile distance
        in 3 dB units x profile_weight + penalties (silent 10, new clipping 2, new clicks 1). max_renders caps
        the renders (points x probes). finish=restore (default) writes every original back and returns the best
        values as falcon_native_edit changes; keep_best leaves the best point written. Background job like
        falcon_native_param_sweep (wait_seconds, falcon_native_job_result, resume_job_id). The result is the
        measured-closest point among those tried, not a perceptual verdict: render and listen to confirm.
        """
        if sample_rate not in (44100, 48000, 96000):
            raise ValueError("sample_rate must be 44100, 48000 or 96000")
        # Direct (in-process) callers may pass plain dicts; MCP calls arrive validated.
        parameters = [TuneParam.model_validate(p) for p in parameters]
        target = target and {k: TargetSpec.model_validate(v) for k, v in target.items()}
        probes = probes and [Probe.model_validate(p) for p in probes]
        reference = reference and ReferenceGoal.model_validate(reference)
        if not (target or terms or reference):
            raise ValueError("Give a goal: target, terms, reference, or a combination")
        labels = [f"{p.selector}.{p.name}" for p in parameters]
        if len(set(labels)) != len(labels):
            raise ValueError("parameters must not repeat")
        probe_list = probes or [Probe()]
        if len({(p.note, p.velocity) for p in probe_list}) != len(probe_list):
            raise ValueError("probes must not repeat")
        budget = max_renders // len(probe_list)
        if budget < 3:
            raise ValueError("max_renders allows fewer than 3 points with these probes; raise it or use fewer probes")
        if terms:
            vocabulary_targets(terms)  # raises on unknown words before anything renders
        explicit = {name: s.model_dump(exclude_none=True) for name, s in (target or {}).items()}

        nodes = await read_nodes(host, session_id, list(dict.fromkeys(p.selector for p in parameters)), None)
        params = []
        for spec in parameters:
            node = nodes[spec.selector]
            if spec.name not in node["attributes"]:
                raise ValueError(f"{spec.name} not found on {spec.selector}; read it with falcon_native_edit")
            definition = next((d for d in node["indexed_definitions"] if d["name"] == spec.name), None)
            if definition is None:
                raise ValueError(f"{spec.selector}.{spec.name} is not in the official index")
            params.append(tune.make_param(spec.selector, spec.name, definition, node["attributes"][spec.name],
                                          spec.min, spec.max, spec.scale, spec.categorical, spec.values))

        ref_profile, ref_target, ref_info, warnings = None, {}, None, []
        if reference:
            audio, rate = await asyncio.to_thread(read_audio, config.audio_path(reference.path))
            report = await asyncio.to_thread(listen.listen, audio, rate, reference.expected_note,
                                             reference.note_on_seconds, reference.note_off_seconds, False)
            if report["level"]["silent"]:
                raise ValueError("Reference audio is silent")
            ref_target = listen.target_from_reference(report, reference.features)
            if reference.profile_weight > 0:
                ref_profile = timbre_profile.spectral_profile(audio, rate, reference.note_on_seconds,
                                                              reference.note_off_seconds)
            ref_info = {"path": reference.path, "targets_from_reference": sorted(ref_target),
                        "profile_segments": sorted(ref_profile["segments"]) if ref_profile else []}
            if reference.expected_note is not None and any(abs(p.note - reference.expected_note) > 2 for p in probe_list):
                warnings.append("Some probe notes are more than 2 semitones from the reference note; spectral "
                                "envelope and pitch-dependent features are not comparable across registers")
            if reference.note_off_seconds is None:
                warnings.append("reference.note_off_seconds missing: release and tail segment are estimated")
        static_target = {**ref_target, **explicit}
        seconds = max(1.0, START_SECONDS + hold_seconds + tail_seconds)
        key = {"params": [p.model_dump() for p in parameters], "target": explicit, "terms": terms,
               "reference": reference and reference.model_dump(), "probes": [p.model_dump() for p in probe_list],
               "channel": channel, "hold": hold_seconds, "tail": tail_seconds, "rate": sample_rate,
               "max_renders": max_renders, "finish": finish}

        async def work(job_id, progress, checkpoint):
            original = {p.label: p.original_raw for p in params}
            state = {"raw": dict(original), "revision": None}
            if checkpoint.revision is not None:
                if checkpoint.meta.get("original") != original:
                    raise ValueError("Parameters differ from the checkpointed run's originals; start a new run")
                await host.request(session_id, "status", {"expected_revision": checkpoint.revision})
            else:
                status = await host.request(session_id, "status", {})
                checkpoint.meta["original"] = original
                checkpoint.revision = status["revision"]
            state["revision"] = checkpoint.revision
            meta = checkpoint.meta
            progress.update(stage="tuning", total=budget * len(probe_list))
            audit.event("native_tune_start", session_id=session_id, parameters=labels, job=job_id,
                        goal={"target": sorted(static_target), "terms": terms, "reference": bool(reference)})

            async def write(values):
                edits: dict[str, list] = {}
                for p, value in zip(params, values):
                    raw = state["raw"][p.label]
                    if not _same(raw, value, p.kind):
                        edits.setdefault(p.selector, []).append({"name": p.name, "value": value, "expected": raw})
                if not edits:
                    return
                result = await host.request(session_id, "edit_batch", {
                    "edits": [{"selector": s, "changes": c} for s, c in edits.items()],
                    "expected_revision": state["revision"]}, **({"timeout": render_timeout_seconds}
                                                                if render_timeout_seconds else {}))
                for node in result["readback"]:
                    for p in params:
                        if p.selector == node["selector"] and p.name in node["attributes"]:
                            state["raw"][p.label] = node["attributes"][p.name]
                state["revision"] = result["revision"]

            def probe_target(index: int) -> dict:
                return {**meta.get("term_targets", {}).get(str(index), {}), **static_target}

            def score(index: int, features: dict, profile_db: float | None) -> dict:
                baseline = meta.get("baseline_features", {}).get(str(index))
                return tune.loss_for(features, profile_db, probe_target(index),
                                     reference.profile_weight if reference else 0.0, baseline)

            async def evaluate(values, phase):
                unit = tune._key(values)
                if unit not in checkpoint:
                    await write(values)
                    rendered = []
                    for index, probe in enumerate(probe_list):
                        _, audio, rate, _ = await _render(
                            host, config, session_id, "tune",
                            [{"note": probe.note, "velocity": probe.velocity, "channel": channel,
                              "start_seconds": START_SECONDS, "duration_seconds": hold_seconds}],
                            seconds, sample_rate, state["revision"], False, render_timeout_seconds)
                        report = await asyncio.to_thread(
                            listen.listen, audio, rate, expected_note=probe.note, note_on_seconds=START_SECONDS,
                            note_off_seconds=START_SECONDS + hold_seconds, include_ascii=False)
                        features = listen.feature_vector(report)
                        profile = None
                        if ref_profile is not None and not features.get("silent"):
                            mine = timbre_profile.spectral_profile(audio, rate, START_SECONDS,
                                                                   START_SECONDS + hold_seconds)
                            profile = timbre_profile.profile_distance(mine, ref_profile)
                        rendered.append({"features": features, "profile": profile})
                        progress["done"] = progress.get("done", 0) + 1
                    checkpoint.record(unit, {"values": values, "phase": phase, "probes": rendered})
                saved = checkpoint.completed[unit]
                if phase == "baseline" and "baseline_features" not in meta:
                    meta["baseline_features"] = {str(i): r["features"] for i, r in enumerate(saved["probes"])}
                    if terms:
                        built = {str(i): vocabulary_targets(terms, r["features"]) for i, r in enumerate(saved["probes"])
                                 if not r["features"].get("silent")}
                        if len(built) < len(probe_list):
                            raise ValueError("A probe's baseline render is silent; terms need a sounding baseline")
                        meta["term_targets"] = {i: b["target"] for i, b in built.items()}
                        meta["term_conflicts"] = sorted({c for b in built.values() for c in b["conflicts"]})
                    checkpoint.save()
                probes_scored = []
                for index, r in enumerate(saved["probes"]):
                    profile_db = r["profile"]["distance_db"] if r["profile"] else None
                    probes_scored.append(score(index, r["features"], profile_db))
                loss = sum(s["loss"] for s in probes_scored) / len(probes_scored)
                violations = sorted({v for s in probes_scored for v in s["violations"]})
                return {"loss": round(loss, 4), "violations": violations, "features": saved["probes"][0]["features"],
                        "probe_losses": [s["loss"] for s in probes_scored],
                        "parts": [s.get("parts", {}) for s in probes_scored]}

            failure, outcome = None, None
            try:
                outcome = await tune.search(params, evaluate, budget)
            except Exception as exc:  # noqa: BLE001 - restore first, then re-raise with the outcome.
                failure = exc
            finally:
                restore = await finish_state(outcome, failure)
            if failure is not None:
                raise RuntimeError(f"Tuning failed after {len(checkpoint.completed)} point(s): {failure}; "
                                   f"originals restored: {restore.get('restored')}") from failure
            return report_for(outcome, restore, checkpoint, probe_target, meta)

        async def finish_state(outcome, failure) -> dict:
            """Write the originals back (or the best point for keep_best), even after a failure."""
            keep = finish == "keep_best" and failure is None and outcome is not None
            goal = outcome["best_values"] if keep else [_cast(p.original_raw, p.kind) for p in params]
            info = {"finish": "keep_best" if keep else "restore"}
            try:
                await write_final(goal)
                if keep:
                    info.update(kept={p.label: state_raw[p.label] for p in params})
                else:
                    info["restored"] = all(_same(state_raw[p.label], _cast(p.original_raw, p.kind), p.kind)
                                           for p in params)
            except Exception as exc:  # noqa: BLE001 - report, never mask the search's own outcome.
                info.update(restored=False, error=str(exc),
                            action="Inspect the tuned nodes with falcon_native_edit and write the originals: "
                                   + ", ".join(f"{p.label}={p.original_raw}" for p in params))
            audit.event("native_tune_finish", session_id=session_id, **info)
            return info

        # Shared between work() and finish_state(); the job owns the session while it runs.
        state_raw: dict = {}

        async def write_final(values):
            current = await read_nodes(host, session_id, list(dict.fromkeys(p.selector for p in params)), None)
            edits: dict[str, list] = {}
            for p, value in zip(params, values):
                raw = current[p.selector]["attributes"][p.name]
                state_raw[p.label] = raw
                if not _same(raw, value, p.kind):
                    edits.setdefault(p.selector, []).append({"name": p.name, "value": value, "expected": raw})
            if not edits:
                return
            status = await host.request(session_id, "status", {})
            result = await host.request(session_id, "edit_batch", {
                "edits": [{"selector": s, "changes": c} for s, c in edits.items()],
                "expected_revision": status["revision"]})
            for node in result["readback"]:
                for p in params:
                    if p.selector == node["selector"] and p.name in node["attributes"]:
                        state_raw[p.label] = node["attributes"][p.name]

        def report_for(outcome, restore, checkpoint, probe_target, meta) -> dict:
            saved = checkpoint.completed
            base_unit = tune._key([p.original for p in params])
            best_unit = tune._key(outcome["best_values"])

            def side(unit):
                entry, result = saved[unit], []
                for index, (probe, r) in enumerate(zip(probe_list, entry["probes"])):
                    row = {"note": probe.note, "velocity": probe.velocity}
                    t = probe_target(index)
                    if t:
                        row["targets"] = _rows(r["features"], t)
                    if r["profile"]:
                        row["spectral_envelope"] = {k: r["profile"][k] for k in
                                                    ("distance_db", "per_segment_db", "largest_differences")}
                    result.append(row)
                return result

            base_loss, best_loss = outcome["baseline"]["loss"], outcome["best"]["loss"]
            changes = [{"parameter": p.label, "from": p.original_raw, "to": value}
                       for p, value in zip(params, outcome["best_values"]) if not _same(p.original_raw, value, p.kind)]
            apply = {}
            for p, value in zip(params, outcome["best_values"]):
                if not _same(p.original_raw, value, p.kind):
                    apply.setdefault(p.selector, []).append({"name": p.name, "value": value,
                                                             "expected": p.original_raw})
            history = outcome["history"]
            next_steps = []
            if outcome["stop_reason"] == "no_parameter_moves_the_goal":
                next_steps.append("No chosen parameter moved the goal: pick other parameters (see the sensitivity table "
                                  "and falcon_native_param_sweep) or add a module with falcon_native_structure.")
            elif best_loss > 0.3:
                next_steps.append("Goal not reached with these parameters and ranges: read the remaining target rows "
                                  "and largest spectral differences, then add or widen parameters, or change structure "
                                  "(filter type, waveform, extra layer).")
            if outcome["stop_reason"] == "budget":
                next_steps.append("Stopped on max_renders: rerun from the best point (apply it first) with a narrower "
                                  "range, or raise max_renders.")
            next_steps.append("Render the best point with falcon_native_render (musical test phrase for the role) and "
                              "check falcon_listen findings; ask the user to listen before accepting.")
            result = {
                "stop_reason": outcome["stop_reason"],
                "loss": {"baseline": base_loss, "best": best_loss,
                         "improvement_percent": round(100 * (base_loss - best_loss) / base_loss, 1) if base_loss else 0.0,
                         "per_probe_best": outcome["best"].get("probe_losses"),
                         "parts_best": outcome["best"].get("parts")},
                "changes": changes,
                "apply_with_falcon_native_edit": [{"selector": s, "changes": c} for s, c in apply.items()]
                if restore.get("finish") == "restore" else None,
                "state": restore,
                "baseline": side(base_unit), "best": side(best_unit),
                "best_violations": outcome["best"].get("violations", []),
                "sensitivity": outcome["sensitivity"],
                "categorical_parameters": outcome["categorical"],
                "points_evaluated": outcome["evaluations"], "renders": outcome["evaluations"] * len(probe_list),
                "history": history[-MAX_HISTORY_ROWS:], "history_truncated": len(history) > MAX_HISTORY_ROWS,
                "parameters": [{"parameter": p.label, "original": p.original_raw,
                                "range": p.choices if p.choices is not None else [p.low, p.high],
                                "scale": "categorical" if p.choices is not None else p.scale} for p in params],
                "goal": {"target": static_target or None, "terms": terms,
                         "term_targets": meta.get("term_targets"), "term_conflicts": meta.get("term_conflicts"),
                         "reference": ref_info},
                "warnings": warnings,
                "next_steps": next_steps,
                "definition": "loss per probe = target distance (falcon_match_target) + spectral-envelope distance / "
                              "3 dB x profile_weight + penalties (silent 10, new clipping 2, new clicks 1); mean over "
                              "probes. 0 = every target met and envelope identical.",
                "limitations": "Best among tried points, measured on single-note offline renders; local search can "
                               "stop in a local optimum. Measurements steer edits; they are not a perceptual verdict.",
            }
            return result

        job_id = jobs.submit("tune", session_id, key, work, resume_job_id)
        return await jobs.wait(job_id, wait_seconds)
