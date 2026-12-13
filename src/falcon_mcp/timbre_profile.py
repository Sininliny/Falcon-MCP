"""Level-normalized third-octave spectral envelope per note segment (attack, body, tail) and its distance.

Scalar features (centroid, a few bands, harmonic tilt) cannot tell two timbres apart when their energy sits in
different places with the same balance point. The profile keeps the whole spectral envelope curve, and keeps it
separately for the onset, the held part and the release, so a match also covers how the sound evolves.
"""

from __future__ import annotations

import math

import numpy as np

# ISO third-octave centres from 31.5 Hz to 16 kHz.
CENTERS = [31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800, 1000, 1250, 1600, 2000,
           2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000]
SEGMENT_WEIGHTS = {"attack": 0.25, "body": 0.6, "tail": 0.15}
ATTACK_SECONDS = 0.12
TAIL_SECONDS = 0.4
FLOOR_DB = -50.0  # bands below this (re the segment total) in both curves are ignored
CAP_DB = 24.0  # one empty band must not dominate the mean
REGION_DB = 3.0


def _onset(mono: np.ndarray, rate: int) -> float:
    hop = max(1, rate // 1000)
    frames = np.sqrt(np.convolve(mono ** 2, np.ones(hop * 2) / (hop * 2), mode="same"))[::hop]
    if not len(frames) or frames.max() <= 0:
        return 0.0
    above = np.nonzero(frames >= frames.max() * 10 ** (-40 / 20))[0]
    return float(above[0] * hop / rate) if len(above) else 0.0


def _bands(segment: np.ndarray, rate: int) -> tuple[list[float | None], float]:
    """Third-octave band levels in dB re the segment's total power, and the segment RMS in dBFS."""
    size = 1 << max(10, min(15, int(math.log2(max(len(segment), 1024)))))
    window = np.hanning(min(size, len(segment)))
    power = np.zeros(size // 2 + 1)
    hop = len(window) // 2 or 1
    for start in range(0, max(len(segment) - len(window), 0) + 1, hop):
        chunk = segment[start:start + len(window)]
        if len(chunk) < len(window):
            break
        power += np.abs(np.fft.rfft(chunk * window, size)) ** 2
    freqs = np.fft.rfftfreq(size, 1 / rate)
    total = float(power.sum())
    rms = math.sqrt(float(np.mean(segment ** 2))) if len(segment) else 0.0
    levels = []
    for centre in CENTERS:
        low, high = centre / 2 ** (1 / 6), centre * 2 ** (1 / 6)
        if low >= rate / 2:
            levels.append(None)
            continue
        share = float(power[(freqs >= low) & (freqs < high)].sum()) / max(total, 1e-30)
        levels.append(round(10 * math.log10(max(share, 1e-12)), 2))
    return levels, (20 * math.log10(rms) if rms > 0 else -math.inf)


def spectral_profile(audio: np.ndarray, rate: int, note_on_seconds: float | None = None,
                     note_off_seconds: float | None = None) -> dict:
    """Profile of one single-note render: {segment: {"bands_db": [...], "rms_dbfs": x, "range_s": [a, b]}}.

    attack = first 120 ms after the detected onset, body = the rest of the held part, tail = 400 ms after
    note-off. A segment shorter than 50 ms or below -90 dBFS is left out."""
    data = np.asarray(audio, dtype=np.float64)
    mono = data.mean(axis=1) if data.ndim == 2 else data
    length = len(mono) / rate
    onset = max(_onset(mono, rate), note_on_seconds or 0.0)
    off = note_off_seconds if note_off_seconds and note_off_seconds > onset else length
    ranges = {"attack": (onset, min(onset + ATTACK_SECONDS, off)), "body": (onset + ATTACK_SECONDS, off),
              "tail": (off, min(off + TAIL_SECONDS, length))}
    out = {"centers_hz": CENTERS, "segments": {}}
    for name, (start, stop) in ranges.items():
        if stop - start < 0.05:
            continue
        segment = mono[int(start * rate):int(stop * rate)]
        bands, rms = _bands(segment, rate)
        if rms < -90:
            continue
        out["segments"][name] = {"bands_db": bands, "rms_dbfs": round(rms, 2), "range_s": [round(start, 3), round(stop, 3)]}
    return out


def _hz(value: float) -> str:
    return f"{value / 1000:g} kHz" if value >= 1000 else f"{value:g} Hz"


def profile_distance(candidate: dict, reference: dict) -> dict:
    """Mean absolute band difference in dB per segment, weighted over segments, plus the largest regions.

    Regions are runs of adjacent bands where the candidate is at least 3 dB above or below the reference."""
    per_segment, regions, weight_sum, total = {}, [], 0.0, 0.0
    for name, weight in SEGMENT_WEIGHTS.items():
        a, b = candidate["segments"].get(name), reference["segments"].get(name)
        if not a or not b:
            continue
        diffs = []
        for x, y in zip(a["bands_db"], b["bands_db"]):
            if x is None or y is None or max(x, y) < FLOOR_DB:
                diffs.append(None)
                continue
            diffs.append(max(-CAP_DB, min(CAP_DB, max(x, FLOOR_DB) - max(y, FLOOR_DB))))
        used = [abs(d) for d in diffs if d is not None]
        if not used:
            continue
        mean = sum(used) / len(used)
        per_segment[name] = round(mean, 2)
        total += weight * mean
        weight_sum += weight
        run = []
        for index, diff in enumerate(diffs + [None]):
            sign = 0 if diff is None or abs(diff) < REGION_DB else (1 if diff > 0 else -1)
            if run and (sign == 0 or sign != run[0][1]):
                values = [d for _, _, d in run]
                regions.append({"segment": name, "from_hz": CENTERS[run[0][0]], "to_hz": CENTERS[run[-1][0]],
                                "mean_db": round(sum(values) / len(values), 1),
                                "area": sum(abs(v) for v in values) * weight})
                run = []
            if sign:
                run.append((index, sign, diff))
    regions.sort(key=lambda r: -r["area"])
    text = [f"{r['segment']} {_hz(r['from_hz'])}-{_hz(r['to_hz'])}: {abs(r['mean_db'])} dB "
            f"{'above' if r['mean_db'] > 0 else 'below'} the reference" for r in regions[:4]]
    return {"distance_db": round(total / weight_sum, 2) if weight_sum else None, "per_segment_db": per_segment,
            "largest_differences": text,
            "definition": "mean |candidate - reference| over third-octave bands (level-normalized per segment), "
                          "weighted attack 0.25 / body 0.6 / tail 0.15"}
