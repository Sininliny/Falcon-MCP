"""Closed-loop parameter search: measure what each parameter does, then move several toward a measured goal.

Pure logic. The caller supplies evaluate(values) -> {"loss": float, ...}; this module decides which values to
try. The search is a bounded, derivative-free pattern search in a normalized [0, 1] space (log-scaled for wide
positive ranges such as cutoff and times), because renders are slow, slightly noisy and some parameters are
discrete. Every evaluated point is cached by its written values, so a resumed run replays without rendering.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import listen

LOG_SPAN = 50.0  # positive ranges wider than this ratio are searched on a log scale
MAX_CATEGORICAL = 12
INITIAL_STEP = 0.25
MIN_STEP = 1 / 64
IMPROVEMENT = 0.01  # loss must drop by this much (absolute) to count; renders are not perfectly repeatable
SILENT_LOSS = 10.0
CLIP_PENALTY = 2.0
CLICK_PENALTY = 1.0
PROFILE_UNIT_DB = 3.0


@dataclass
class Param:
    selector: str
    name: str
    kind: str  # float | int | bool
    low: float
    high: float
    original_raw: str
    original: float | int | bool
    scale: str = "linear"
    choices: list | None = None  # categorical: try every value once instead of stepping

    @property
    def label(self) -> str:
        return f"{self.selector}.{self.name}"

    def to_unit(self, value) -> float:
        if self.choices is not None:
            return 0.0
        value = float(value)
        if self.high <= self.low:
            return 0.0
        if self.scale == "log":
            return (math.log(value) - math.log(self.low)) / (math.log(self.high) - math.log(self.low))
        return (value - self.low) / (self.high - self.low)

    def from_unit(self, unit: float):
        unit = min(1.0, max(0.0, unit))
        if self.scale == "log":
            value = math.exp(math.log(self.low) + unit * (math.log(self.high) - math.log(self.low)))
        else:
            value = self.low + unit * (self.high - self.low)
        if self.kind == "int":
            return round(value)
        return float(f"{value:.6g}")


def make_param(selector: str, name: str, definition: dict, raw: str, low=None, high=None, scale="auto",
               categorical=None, values=None) -> Param:
    kind = {"bool": "bool", "boolean": "bool", "int": "int", "integer": "int"}.get(definition["type"], "float")
    if definition["type"] not in {"float", "int", "integer", "bool", "boolean"}:
        raise ValueError(f"{selector}.{name} is {definition['type']}; only numeric/boolean parameters can be tuned")
    if definition.get("readOnly"):
        raise ValueError(f"{selector}.{name} is read-only in the official index")
    if kind == "bool":
        original = raw in {"1", "true"}
    elif kind == "int":
        original = int(float(raw))
    else:
        # Keep integral spellings as ints so writing the original back restores the identical string.
        original = int(raw) if raw.lstrip("-").isdigit() else float(raw)
    if kind == "bool":
        return Param(selector, name, kind, 0, 1, raw, original, choices=[False, True])
    index_low = float(definition["min"]) if definition.get("min") not in (None, "") else None
    index_high = float(definition["max"]) if definition.get("max") not in (None, "") else None
    low = index_low if low is None else float(low)
    high = index_high if high is None else float(high)
    if low is None or high is None or not high > low:
        raise ValueError(f"{selector}.{name}: give min and max; the index has no usable range")
    if index_low is not None and index_high is not None and index_high >= index_low and \
            not (index_low <= low and high <= index_high):
        raise ValueError(f"{selector}.{name}: {low}..{high} is outside the indexed range {index_low}..{index_high}")
    if values is not None:
        for value in values:
            if not low <= float(value) <= high:
                raise ValueError(f"{selector}.{name}: value {value} is outside {low}..{high}")
        return Param(selector, name, kind, low, high, raw, original,
                     choices=[int(v) if kind == "int" else float(v) for v in values])
    if categorical is None:
        categorical = kind == "int" and high - low + 1 <= MAX_CATEGORICAL
    if categorical:
        if kind != "int" or high - low + 1 > MAX_CATEGORICAL:
            raise ValueError(f"{selector}.{name}: categorical search needs an int range of at most "
                             f"{MAX_CATEGORICAL} values, or explicit values")
        return Param(selector, name, kind, low, high, raw, original, choices=list(range(int(low), int(high) + 1)))
    if scale == "auto":
        scale = "log" if low > 0 and high / low >= LOG_SPAN else "linear"
    if scale == "log" and low <= 0:
        raise ValueError(f"{selector}.{name}: log scale needs a positive min")
    return Param(selector, name, kind, low, high, raw, original, scale=scale)


def loss_for(features: dict, profile_distance_db: float | None, target: dict | None, profile_weight: float,
             baseline: dict | None) -> dict:
    """Loss of one probe render. target distance (falcon_match_target units) + profile distance in 3 dB units
    x profile_weight + penalties for silence, new clipping and new clicks relative to the baseline."""
    if features.get("silent"):
        return {"loss": SILENT_LOSS, "violations": ["silent"]}
    loss, violations, parts = 0.0, [], {}
    if target:
        evaluation = listen.evaluate_features(features, target)
        parts["target"] = evaluation["distance"]
        loss += evaluation["distance"]
    if profile_distance_db is not None:
        parts["profile"] = round(profile_weight * profile_distance_db / PROFILE_UNIT_DB, 4)
        loss += parts["profile"]
    if baseline is not None:
        if features.get("peak_dbfs", -99) >= -0.1 and baseline.get("peak_dbfs", -99) < -0.1:
            violations.append("clipping")
            loss += CLIP_PENALTY
        if (features.get("click_count") or 0) > (baseline.get("click_count") or 0):
            violations.append("new_clicks")
            loss += CLICK_PENALTY
    return {"loss": round(loss, 4), "violations": violations, "parts": parts}


@dataclass
class SearchState:
    params: list[Param]
    budget: int  # evaluations (each may be several renders)
    history: list[dict] = field(default_factory=list)
    stop_reason: str | None = None


def _key(values: list) -> str:
    return "|".join(repr(v) for v in values)


async def search(params: list[Param], evaluate, budget: int, initial_step: float = INITIAL_STEP,
                 min_step: float = MIN_STEP) -> dict:
    """Run the search. evaluate(values, phase) -> {"loss": float, "features": {...}}; returns the report.

    Phases: baseline, categorical (every choice of each categorical parameter, one at a time), sensitivity
    (each continuous parameter at -step and +step around the current point) and pattern (coordinate moves
    in the best direction first, halving the step after a full pass without improvement)."""
    cache: dict[str, dict] = {}
    history: list[dict] = []

    async def run(values: list, phase: str) -> dict | None:
        key = _key(values)
        if key in cache:
            return cache[key]
        if len(cache) >= budget:
            return None
        result = await evaluate(list(values), phase)
        cache[key] = result
        history.append({"phase": phase, "values": {p.label: v for p, v in zip(params, values)},
                        "loss": result["loss"], **({"violations": result["violations"]}
                                                    if result.get("violations") else {})})
        return result

    current = [p.original for p in params]
    best = await run(current, "baseline")
    baseline = best
    stop = None

    def better(result) -> bool:
        return result is not None and result["loss"] < best["loss"] - IMPROVEMENT

    # Categorical parameters: exhaustive, one at a time, keeping the best choice before moving on.
    for i, param in enumerate(params):
        if param.choices is None:
            continue
        for choice in param.choices:
            if choice == current[i]:
                continue
            trial = current.copy()
            trial[i] = choice
            result = await run(trial, "categorical")
            if result is None:
                stop = "budget"
                break
            if better(result):
                best, current = result, trial
        if stop:
            break

    continuous = [i for i, p in enumerate(params) if p.choices is None]
    units = {i: params[i].to_unit(current[i]) for i in continuous}
    sensitivity, direction = {}, {}

    def moved(i, unit):
        value = params[i].from_unit(unit)
        if params[i].kind == "int" and value == current[i]:
            value = current[i] + (1 if unit > units[i] else -1)
            value = int(min(params[i].high, max(params[i].low, value)))
        return value

    # Sensitivity: both sides of every continuous parameter around the same point.
    if not stop:
        anchor, anchor_result = current.copy(), best
        for i in continuous:
            rows = {}
            for sign in (-1, 1):
                unit = units[i] + sign * initial_step
                value = moved(i, unit)
                if value == anchor[i]:
                    continue
                trial = anchor.copy()
                trial[i] = value
                result = await run(trial, "sensitivity")
                if result is None:
                    stop = "budget"
                    break
                rows[sign] = (value, result)
            if stop:
                break
            sensitivity[i] = summarize_sensitivity(params[i], anchor[i], anchor_result, rows)
            if rows:
                side, (value, result) = min(rows.items(), key=lambda kv: kv[1][1]["loss"])
                direction[i] = side
                if better(result):
                    best, current = result, [*current[:i], value, *current[i + 1:]]
                    units[i] = params[i].to_unit(value)
        flat = {i for i, s in sensitivity.items() if s["flat"]}
        active = [i for i in continuous if i not in flat]
        active.sort(key=lambda i: -sensitivity.get(i, {}).get("loss_range", 0))
        step = initial_step / 2
        while not stop:
            if best["loss"] <= IMPROVEMENT:
                stop = "goal_met"
                break
            if not active:
                stop = "no_parameter_moves_the_goal"
                break
            if step < min_step:
                stop = "converged"
                break
            improved = False
            for i in active:
                for sign in (direction.get(i, 1), -direction.get(i, 1)):
                    value = moved(i, units[i] + sign * step)
                    if value == current[i]:
                        continue
                    trial = current.copy()
                    trial[i] = value
                    result = await run(trial, "pattern")
                    if result is None:
                        stop = "budget"
                        break
                    if better(result):
                        best, current, improved = result, trial, True
                        units[i], direction[i] = params[i].to_unit(value), sign
                        break
                if stop:
                    break
            if not improved and not stop:
                step /= 2
    if stop is None:
        stop = "goal_met" if best["loss"] <= IMPROVEMENT else "budget"
    return {"best_values": current, "best": best, "baseline": baseline, "history": history,
            "evaluations": len(cache), "stop_reason": stop,
            "sensitivity": [{"parameter": params[i].label, **s} for i, s in sensitivity.items()],
            "categorical": [p.label for p in params if p.choices is not None]}


def summarize_sensitivity(param: Param, anchor, anchor_result: dict, rows: dict) -> dict:
    """What moving one parameter by one search step did: loss at each side and the features it moved most."""
    if not rows:
        return {"flat": True, "reason": "could not move (at range limits)", "loss_range": 0.0}
    losses = [anchor_result["loss"]] + [r["loss"] for _, r in rows.values()]
    moved_features = {}
    base = anchor_result.get("features") or {}
    for value, result in rows.values():
        for name, after in (result.get("features") or {}).items():
            delta = listen.normalized_delta(name, base.get(name), after)
            if delta is not None and abs(delta) >= 0.5:
                moved_features.setdefault(name, {})[f"{value}"] = round(delta, 2)
    top = sorted(moved_features.items(), key=lambda kv: -max(abs(v) for v in kv[1].values()))[:5]
    loss_range = max(losses) - min(losses)
    return {"flat": loss_range < IMPROVEMENT,
            "at": anchor, "loss": {f"{anchor} (start)": anchor_result["loss"],
                                   **{f"{value}": result["loss"] for value, result in rows.values()}},
            "loss_range": round(loss_range, 4),
            "features_moved_in_noticeable_steps": dict(top)}
