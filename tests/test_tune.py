"""falcon_native_tune: closed-loop search against a synthetic native host, and the spectral-envelope profile."""

import hashlib
import json

import numpy as np
import pytest
import soundfile as sf
from mcp.server.fastmcp import FastMCP

from falcon_mcp import timbre_profile, tune
from falcon_mcp.audit import AuditLog
from falcon_mcp.tune_tools import register_tune

SESSION = "b" * 32
RATE = 48000
DEFINITIONS = {
    "Osc": [{"name": "Waveform", "type": "int", "min": 1, "max": 4}],
    "Filter": [{"name": "Cutoff", "type": "float", "min": 20, "max": 20000},
               {"name": "Gain", "type": "float", "min": 0, "max": 4}],
}


def synth(attributes: dict, note: int, velocity: int, seconds: float, start: float, hold: float) -> np.ndarray:
    """1 saw, 2 square, 3 triangle, 4 sine, through a 4-pole-ish low-pass at Cutoff, times Gain."""
    waveform = int(attributes["Osc"]["Waveform"])
    cutoff = float(attributes["Filter"]["Cutoff"])
    gain = float(attributes["Filter"]["Gain"])
    frames = int(seconds * RATE)
    time = np.arange(frames) / RATE
    f0 = 440 * 2 ** ((note - 69) / 12)
    audio = np.zeros(frames)
    for k in range(1, 60):
        if k * f0 >= RATE / 2:
            break
        amp = {1: 1 / k, 2: (1 / k) * (k % 2), 3: (1 / k ** 2) * (k % 2), 4: 1.0 if k == 1 else 0.0}[waveform]
        if amp:
            audio += amp * np.sin(2 * np.pi * k * f0 * time) / (1 + (k * f0 / cutoff) ** 4)
    gate = np.clip((time - start) / 0.01, 0, 1) * np.clip(1 - (time - start - hold) / 0.08, 0, 1)
    return 0.1 * gain * velocity / 127 * audio * gate


class TuneHost:
    def __init__(self, waveform=1, cutoff=5000.0, gain=1.0, fail_after_renders=None):
        self.nodes = {"Osc": {"Waveform": str(waveform), "Name": "Osc"},
                      "Filter": {"Cutoff": f"{cutoff:g}", "Gain": f"{gain:g}", "Name": "Filter"}}
        self.renders = 0
        self.fail_after_renders = fail_after_renders

    def revision(self):
        return hashlib.sha256(json.dumps(self.nodes, sort_keys=True).encode()).hexdigest()

    async def request(self, session_id, op, args, **kwargs):
        assert session_id == SESSION
        if args.get("expected_revision") and args["expected_revision"] != self.revision():
            raise ValueError("Native revision changed; inspect before retrying")
        if op == "status":
            return {"revision": self.revision()}
        if op == "edit_batch":
            writes = [e for e in args["edits"] if e.get("changes")]
            if writes and not args.get("expected_revision"):
                raise ValueError("Native writes require expected_revision")
            for entry in writes:
                for change in entry["changes"]:
                    if self.nodes[entry["selector"]][change["name"]] != change["expected"]:
                        raise ValueError("Native expected-value guard failed")
            for entry in writes:
                for change in entry["changes"]:
                    self.nodes[entry["selector"]][change["name"]] = str(change["value"])
            nodes = [{"selector": e["selector"], "type": e["selector"], "attributes": dict(self.nodes[e["selector"]])}
                     for e in args["edits"]]
            result = {"nodes": nodes, "definitions": {n["type"]: DEFINITIONS[n["type"]] for n in nodes},
                      "revision": self.revision()}
            if writes:
                result["readback"] = [{"selector": e["selector"], "attributes": dict(self.nodes[e["selector"]])}
                                      for e in writes]
            return result
        assert op == "render"
        if self.fail_after_renders is not None and self.renders >= self.fail_after_renders:
            raise RuntimeError("worker crashed during render")
        self.renders += 1
        (event,) = args["notes"]
        audio = synth(self.nodes, event["note"], event["velocity"], args["seconds"], event["start_seconds"],
                      event["duration_seconds"])
        sf.write(args["path"], np.stack([audio, audio], axis=1).astype("float32"), RATE, subtype="FLOAT")
        return {"path": args["path"], "revision": self.revision()}


def tool(config, host):
    mcp = FastMCP("tune-test")
    register_tune(mcp, config, AuditLog(config.log_root), host)
    return mcp._tool_manager.get_tool("falcon_native_tune").fn


CUTOFF = {"selector": "Filter", "name": "Cutoff", "min": 100, "max": 12000}
WAVEFORM = {"selector": "Osc", "name": "Waveform"}
GAIN = {"selector": "Filter", "name": "Gain", "min": 0.5, "max": 2}


@pytest.mark.asyncio
async def test_tune_reaches_a_centroid_target_and_restores(config):
    host = TuneHost(cutoff=6000)
    original = dict(host.nodes["Filter"])
    result = await tool(config, host)(session_id=SESSION, parameters=[CUTOFF, GAIN],
                                      target={"centroid_hz": {"value": 450, "tolerance": 30}},
                                      hold_seconds=0.4, tail_seconds=0.5, max_renders=30, wait_seconds=50)
    assert result["status"] == "done"
    assert result["loss"]["best"] < result["loss"]["baseline"]
    assert result["best"][0]["targets"] == {"met": ["centroid_hz"], "unmet": []}, result["best"]
    assert result["state"]["restored"] and host.nodes["Filter"] == original
    (apply,) = result["apply_with_falcon_native_edit"]
    assert apply["selector"] == "Filter" and apply["changes"][0]["name"] == "Cutoff"
    assert apply["changes"][0]["expected"] == "6000" and apply["changes"][0]["value"] < 6000
    gain = next(s for s in result["sensitivity"] if s["parameter"] == "Filter.Gain")
    assert gain["flat"]  # gain does not move the centroid, so the search drops it
    assert result["renders"] <= 30 and host.renders == result["renders"]


@pytest.mark.asyncio
async def test_tune_matches_a_reference_waveform_and_filter(config):
    reference = synth({"Osc": {"Waveform": "3"}, "Filter": {"Cutoff": "1500", "Gain": "1"}}, 60, 100, 1.0, 0.1, 0.4)
    config.audio_root.mkdir(parents=True, exist_ok=True)
    sf.write(config.audio_root / "ref.wav", np.stack([reference, reference], axis=1).astype("float32"), RATE)
    host = TuneHost(waveform=1, cutoff=6000)
    result = await tool(config, host)(
        session_id=SESSION, parameters=[WAVEFORM, CUTOFF],
        reference={"path": "ref.wav", "expected_note": 60, "note_on_seconds": 0.1, "note_off_seconds": 0.5},
        hold_seconds=0.4, tail_seconds=0.5, max_renders=40, wait_seconds=50)
    assert result["status"] == "done"
    best = {c["parameter"]: c["to"] for c in result["changes"]}
    assert best.get("Osc.Waveform") in (2, 3)  # odd harmonics only, as in the reference
    assert result["loss"]["best"] < 0.5 * result["loss"]["baseline"]
    envelope = result["best"][0]["spectral_envelope"]
    assert envelope["distance_db"] < result["baseline"][0]["spectral_envelope"]["distance_db"]
    assert result["categorical_parameters"] == ["Osc.Waveform"]
    assert host.nodes["Osc"]["Waveform"] == "1"


@pytest.mark.asyncio
async def test_tune_with_terms_keeps_the_best_point(config):
    host = TuneHost(cutoff=3000)
    result = await tool(config, host)(session_id=SESSION, parameters=[CUTOFF], terms=["darker"],
                                      probes=[{"note": 48}, {"note": 60}], hold_seconds=0.4, tail_seconds=0.5,
                                      max_renders=24, finish="keep_best", wait_seconds=50)
    assert result["status"] == "done" and set(result["goal"]["term_targets"]) == {"0", "1"}
    assert result["state"]["finish"] == "keep_best"
    assert float(host.nodes["Filter"]["Cutoff"]) < 3000
    assert result["apply_with_falcon_native_edit"] is None
    assert len(result["loss"]["per_probe_best"]) == 2


@pytest.mark.asyncio
async def test_tune_restores_after_a_failure_and_resumes(config):
    host = TuneHost(cutoff=6000, fail_after_renders=4)
    fn = tool(config, host)
    args = {"session_id": SESSION, "parameters": [CUTOFF], "target": {"centroid_hz": {"value": 450, "tolerance": 20}},
            "hold_seconds": 0.4, "tail_seconds": 0.5, "max_renders": 20, "wait_seconds": 50}
    with pytest.raises(RuntimeError) as info:
        await fn(**args)
    assert "resume_job_id" in str(info.value) and host.nodes["Filter"]["Cutoff"] == "6000"
    job_id = str(info.value).split('resume_job_id="')[1].split('"')[0]
    host.fail_after_renders = None
    renders_before = host.renders
    result = await fn(**args, resume_job_id=job_id)
    assert result["status"] == "done" and result["state"]["restored"]
    assert host.renders - renders_before == result["renders"] - 4  # the four saved points were not re-rendered


@pytest.mark.asyncio
async def test_tune_rejects_bad_goals_and_ranges(config):
    fn = tool(config, TuneHost())
    with pytest.raises(ValueError, match="Give a goal"):
        await fn(session_id=SESSION, parameters=[CUTOFF])
    with pytest.raises(ValueError, match="outside the indexed range"):
        await fn(session_id=SESSION, parameters=[{**CUTOFF, "max": 50000}], target={"centroid_hz": {"value": 1}})
    with pytest.raises(ValueError, match="Unknown terms"):
        await fn(session_id=SESSION, parameters=[CUTOFF], terms=["sparkly_unicorn"])


def test_param_scales():
    log = tune.make_param("F", "Cutoff", DEFINITIONS["Filter"][0], "1000")
    assert log.scale == "log" and abs(log.from_unit(log.to_unit(1000)) - 1000) < 1
    enum = tune.make_param("O", "Waveform", DEFINITIONS["Osc"][0], "1")
    assert enum.choices == [1, 2, 3, 4]
    linear = tune.make_param("F", "Gain", DEFINITIONS["Filter"][1], "1")
    assert linear.scale == "linear" and linear.choices is None
    flag = tune.make_param("F", "Bypass", {"name": "Bypass", "type": "boolean", "min": "false", "max": "true"}, "0")
    assert flag.choices == [False, True] and flag.original is False
    indexed = tune.make_param("F", "Freq", {"name": "Freq", "type": "float", "min": "20.000", "max": "20000.000"},
                              "1000.000", low=100, high=12000)
    assert indexed.scale == "log" and indexed.original == 1000.0


def test_profile_distance_names_the_missing_highs():
    bright = synth({"Osc": {"Waveform": "1"}, "Filter": {"Cutoff": "8000", "Gain": "1"}}, 60, 100, 1.0, 0.1, 0.5)
    dark = synth({"Osc": {"Waveform": "1"}, "Filter": {"Cutoff": "800", "Gain": "1"}}, 60, 100, 1.0, 0.1, 0.5)
    a = timbre_profile.spectral_profile(np.stack([bright, bright], 1), RATE, 0.1, 0.6)
    b = timbre_profile.spectral_profile(np.stack([dark, dark], 1), RATE, 0.1, 0.6)
    assert set(a["segments"]) == {"attack", "body", "tail"}
    same = timbre_profile.profile_distance(a, a)
    assert same["distance_db"] == 0 and not same["largest_differences"]
    diff = timbre_profile.profile_distance(b, a)
    assert diff["distance_db"] > 3
    assert "below the reference" in diff["largest_differences"][0] and "kHz" in diff["largest_differences"][0]
