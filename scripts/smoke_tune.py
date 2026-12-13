"""Licensed Windows Falcon check of falcon_native_tune through real MCP stdio; no editor or desktop input.

Builds a one-oscillator spec (MinBlepGenerator into a keygroup MoogFilter), loads it into an owned host and
renders a reference with Waveform 1 (saw-like) and the filter at --ref-freq. It then moves the patch away
(Waveform 4, near-sine, and the filter at --start-freq) and asks falcon_native_tune to find its way back from
the reference audio alone, with Waveform searched over [1, 4] and the filter frequency on a log scale. A
second run uses terms=["darker"] with finish=keep_best. Nothing is saved. Prints a JSON report.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROGRAM = "Engine[1]/Synth[1]/Children[1]/Part[1]/Program[1]"
NOTE = {"note": 60, "velocity": 100, "start_seconds": 0.1, "duration_seconds": 1.0}
SPEC = {
    "format": "falcon-instrument/1", "name": "MCP Tune Smoke", "polyphony": 8,
    "layers": [{"id": "main", "name": "Main",
                "keygroup_defaults": {"amp_envelope": {"attack": 0.005, "decay": 0.3, "sustain": 0.8, "release": 0.3}},
                "keygroups": [{"id": "all", "name": "All",
                               "oscillators": [{"id": "osc", "module": "MinBlepGenerator",
                                                "params": {"Waveform": 1, "Gain": 0.25}}],
                               "inserts": [{"id": "lp", "module": "MoogFilter", "params": {"Freq": 5000.0}}]}]}],
}


async def run(args):
    home = Path(args.home).resolve()
    home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["FALCON_MCP_HOME"] = str(home)
    params = StdioServerParameters(command=sys.executable, args=["-m", "falcon_mcp", "serve"], env=env)
    report = {"gui_operations": 0, "ref_freq": args.ref_freq, "start_freq": args.start_freq}
    async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
        await client.initialize()

        async def call(name, **arguments):
            response = await client.call_tool(name, arguments)
            if response.isError:
                raise RuntimeError(f"{name}: {response.content}")
            result = dict(response.structuredContent)
            result.pop("result_scope", None)
            return result

        async def job(result):
            while result.get("status") == "running":
                print(json.dumps({"progress": {k: result.get(k) for k in ("stage", "done", "total", "elapsed_seconds")}}),
                      file=sys.stderr, flush=True)
                result = await call("falcon_native_job_result", job_id=result["job_id"], wait_seconds=45)
            return result

        built = await call("falcon_instrument_spec", action="build", spec=SPEC, project=args.project, role="Keys",
                           acknowledged_findings=args.acknowledge)
        report["build"] = {"exported": built["exported"], "path": built.get("path"),
                           "failures": built["acceptance"].get("failures")}
        if not built.get("path"):
            raise RuntimeError(f"build not exported: {report['build']}")
        started = await call("falcon_native_host", action="start")
        session = started["session_id"]
        try:
            await call("falcon_native_file", session_id=session, action="load", kind="program", path=built["path"])

            async def find(kind, selector=PROGRAM, depth=0):
                node = await call("falcon_native_edit", session_id=session, selector=selector)
                if node["type"] == kind:
                    return node
                if depth < 6:
                    for child in node.get("children", []):
                        found = await find(kind, child["selector"], depth + 1)
                        if found:
                            return found
                return None

            osc, filt = await find("MinBlepGenerator"), await find("MoogFilter")
            report["selectors"] = {"osc": osc["selector"], "filter": filt["selector"]}

            async def set_values(waveform, freq):
                for node, name, value in ((osc, "Waveform", waveform), (filt, "Freq", freq)):
                    current = await call("falcon_native_edit", session_id=session, selector=node["selector"])
                    status = await call("falcon_native_host", action="status", session_id=session)
                    await call("falcon_native_edit", session_id=session, selector=node["selector"],
                               expected_revision=status["revision"],
                               changes=[{"name": name, "value": value, "expected": current["attributes"][name]}])

            await set_values(1, args.ref_freq)
            reference = await call("falcon_native_render", session_id=session, seconds=2.1, notes=[NOTE])
            report["reference"] = reference["path"]
            await set_values(4, args.start_freq)

            tuned = await job(await call(
                "falcon_native_tune", session_id=session,
                parameters=[{"selector": osc["selector"], "name": "Waveform", "values": [1, 4]},
                            {"selector": filt["selector"], "name": "Freq", "min": 100, "max": 12000}],
                reference={"path": reference["path"], "expected_note": 60, "note_on_seconds": 0.1,
                           "note_off_seconds": 1.1},
                hold_seconds=1.0, tail_seconds=0.8, max_renders=args.max_renders, wait_seconds=45))
            best = {c["parameter"].rsplit(".", 1)[1]: c["to"] for c in tuned["changes"]}
            report["reference_run"] = {k: tuned.get(k) for k in ("stop_reason", "loss", "changes", "state", "renders",
                                                                 "sensitivity", "best", "warnings")}
            print(json.dumps({"reference_run": report["reference_run"]}, indent=1), file=sys.stderr, flush=True)
            freq = float(best.get("Freq", args.start_freq))
            reference_ok = (tuned["state"].get("restored") is True and best.get("Waveform") == 1
                            and args.ref_freq / args.tolerance <= freq <= args.ref_freq * args.tolerance
                            and tuned["loss"]["improvement_percent"] >= 50)

            darker = await job(await call(
                "falcon_native_tune", session_id=session,
                parameters=[{"selector": filt["selector"], "name": "Freq", "min": 100, "max": 12000}],
                terms=["darker"], hold_seconds=1.0, tail_seconds=0.8, max_renders=16, finish="keep_best",
                wait_seconds=45))
            after = await call("falcon_native_edit", session_id=session, selector=filt["selector"])
            report["darker_run"] = {k: darker.get(k) for k in ("stop_reason", "loss", "changes", "state", "renders",
                                                               "goal")}
            report["darker_run"]["freq_after"] = after["attributes"]["Freq"]
            darker_ok = (darker["state"].get("finish") == "keep_best"
                         and float(after["attributes"]["Freq"]) < args.start_freq
                         and darker["loss"]["best"] < darker["loss"]["baseline"])
        finally:
            await call("falcon_native_host", action="stop", session_id=session)
    report["checks"] = {"reference_found_waveform_and_freq": reference_ok, "darker_kept_lower_freq": darker_ok}
    report["passed"] = reference_ok and darker_ok
    print(json.dumps(report, indent=1))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", default=".runtime/tune-acceptance")
    parser.add_argument("--project", default="tune-smoke")
    parser.add_argument("--ref-freq", type=float, default=900.0)
    parser.add_argument("--start-freq", type=float, default=5000.0)
    parser.add_argument("--tolerance", type=float, default=1.6, help="Accepted ratio between found and true Freq")
    parser.add_argument("--max-renders", type=int, default=40)
    parser.add_argument("--acknowledge", nargs="*", default=[])
    sys.exit(asyncio.run(run(parser.parse_args())))
