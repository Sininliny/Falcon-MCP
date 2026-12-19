"""Native audio delivery for agents whose model can hear (e.g. audio-capable chat models via MCP).

Builds one listening clip from renders/captures under FALCON_AUDIO_ROOT: selected segments, optional
loudness matching, labelled gaps and a timeline, then encodes it inside a byte budget so the MCP client can
pass it to the model as an audio content block. The text tools (falcon_listen, diffs, targets) stay the
source of numbers; this clip is for perceptual judgments.

Delivery is opt-in (FALCON_MCP_AUDIO_OUTPUT=on): some clients break the whole conversation when an audio
block reaches a model without audio input, so the server never sends audio unless told the client can hear.
"""

from __future__ import annotations

import base64
import hashlib
import io
import os
import time
from dataclasses import dataclass
from math import gcd
from pathlib import Path

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from . import audition as au

ENV_SWITCH = "FALCON_MCP_AUDIO_OUTPUT"
ENV_MAX_BYTES = "FALCON_MCP_AUDIO_MAX_BYTES"
ENV_MAX_SECONDS = "FALCON_MCP_AUDIO_MAX_SECONDS"
DEFAULT_MAX_BYTES = 4 * 1024 * 1024  # Base64 adds a third: ~5.3 MiB, under the 8 MiB message cap some clients use.
HARD_MAX_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_SECONDS = 120.0
MAX_SOURCE_SECONDS = 1200.0
MAX_RATE = 48000  # Highest PCM rate audio-capable chat APIs document; higher renders are resampled.
MP3_RATES = (48000, 44100, 32000, 24000, 22050, 16000)
PEAK_CEILING = 10 ** (-1.0 / 20)
MIME = {"wav": "audio/wav", "mp3": "audio/mpeg"}
LIMITATIONS = (
    "The clip is an encoded copy (format, rate and channels as reported); lossy MP3 or a lower rate can hide "
    "air, noise and aliasing. Numbers (pitch, LUFS, envelope, spectra) still come from falcon_listen and the "
    "other text tools. What the model hears is its own impression, not the user's verdict.")


class HearError(ValueError):
    """A request that cannot be turned into a clip (disabled, too long, unreadable)."""


def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "off").strip().lower() in {"1", "on", "true", "yes"}


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def max_bytes() -> int:
    return int(min(max(_env_number(ENV_MAX_BYTES, DEFAULT_MAX_BYTES), 64 * 1024), HARD_MAX_BYTES))


def max_seconds() -> float:
    return min(max(_env_number(ENV_MAX_SECONDS, DEFAULT_MAX_SECONDS), 1.0), MAX_SOURCE_SECONDS)


def status() -> dict:
    return {"enabled": enabled(), "switch": f"{ENV_SWITCH}=on", "max_bytes": max_bytes(),
            "max_seconds": max_seconds(),
            "mp3": "MP3" in sf.available_formats(),
            "note": ("Only enable for an MCP client whose model accepts audio input; an audio block sent to a "
                     "text-only model can break the conversation in some clients.")}


@dataclass
class Segment:
    path: Path
    label: str
    start: float
    duration: float | None
    gain_db: float | None


def read_segment(seg: Segment) -> tuple[np.ndarray, int, dict]:
    with sf.SoundFile(seg.path) as handle:
        rate, frames = handle.samplerate, handle.frames
        if not 8000 <= rate <= 192000:
            raise HearError(f"{seg.path.name}: supported sample rates are 8000..192000 Hz")
        if handle.channels > 8 or frames == 0:
            raise HearError(f"{seg.path.name}: audio must contain 1..8 channels and at least one frame")
        start = round(seg.start * rate)
        if start >= frames:
            raise HearError(f"{seg.path.name}: start_seconds {seg.start:g} is past the end ({frames / rate:.3f} s)")
        stop = frames if seg.duration is None else min(frames, start + round(seg.duration * rate))
        if (stop - start) / rate > MAX_SOURCE_SECONDS:
            raise HearError(f"{seg.path.name}: select at most {MAX_SOURCE_SECONDS:g} s with duration_seconds")
        handle.seek(start)
        audio = handle.read(stop - start, dtype="float32", always_2d=True)
    if not np.isfinite(audio).all():
        raise HearError(f"{seg.path.name}: audio contains NaN or infinity")
    info = {"source_seconds": round(frames / rate, 3), "source_start": round(start / rate, 3),
            "source_end": round(stop / rate, 3), "source_rate": rate, "source_channels": int(audio.shape[1])}
    return audio, rate, info


def resample(audio: np.ndarray, rate: int, target: int) -> np.ndarray:
    if rate == target:
        return audio
    factor = gcd(rate, target)
    return resample_poly(audio, target // factor, rate // factor, axis=0).astype(np.float32)


def to_channels(audio: np.ndarray, channels: int) -> np.ndarray:
    if audio.shape[1] == channels:
        return audio
    mono = audio.mean(axis=1, keepdims=True)
    return mono if channels == 1 else np.repeat(mono, channels, axis=1)


def assemble(segments: list[Segment], *, loudness_match: bool, gap_seconds: float,
             target_lufs: float | None) -> tuple[np.ndarray, int, list[dict], dict]:
    """Concatenate segments (gap between) at one rate and channel count; return audio, rate, timeline, levels."""
    loaded = [read_segment(s) for s in segments]
    rate = min(max(r for _, r, _ in loaded), MAX_RATE)
    channels = max(a.shape[1] for a, _, _ in loaded)
    channels = min(channels, 2)
    parts = [to_channels(resample(a, r, rate), channels) for a, r, _ in loaded]
    levels = {s.label: au.level(p, rate) for s, p in zip(segments, parts)}
    plan = None
    gains = {s.label: 0.0 for s in segments}
    if loudness_match and (len(segments) > 1 or target_lufs is not None):
        plan = au.loudness_plan(levels, target_lufs)
        gains.update(plan["gains_db"])
    for s in segments:
        if s.gain_db is not None:
            gains[s.label] = s.gain_db  # An explicit gain wins over matching for that segment.
    parts = [p * np.float32(10 ** (gains[s.label] / 20)) for s, p in zip(segments, parts)]
    peak = max(float(np.max(np.abs(p))) if p.size else 0.0 for p in parts)
    lowered = 0.0
    if peak > PEAK_CEILING:
        lowered = 20 * np.log10(peak / PEAK_CEILING)
        parts = [p * np.float32(PEAK_CEILING / peak) for p in parts]
    gap = np.zeros((round(gap_seconds * rate), channels), dtype=np.float32)
    timeline, chunks, cursor = [], [], 0
    for index, (s, p, (_, _, info)) in enumerate(zip(segments, parts, loaded)):
        if index:
            chunks.append(gap)
            cursor += len(gap)
        timeline.append({"label": s.label, "clip_start": round(cursor / rate, 3),
                         "clip_end": round((cursor + len(p)) / rate, 3), "path": str(s.path),
                         "gain_db": round(gains[s.label] - lowered, 2), "level_before_gain": levels[s.label],
                         **info})
        chunks.append(p)
        cursor += len(p)
    loudness = {"matched": plan is not None, "plan": plan, "lowered_for_peaks_db": round(lowered, 2)}
    return np.concatenate(chunks), rate, timeline, loudness


def encode(audio: np.ndarray, rate: int, fmt: str) -> bytes:
    buffer = io.BytesIO()
    if fmt == "wav":
        sf.write(buffer, audio, rate, format="WAV", subtype="PCM_16")
    else:
        sf.write(buffer, audio, rate, format="MP3")
    return buffer.getvalue()


def _mp3_rate(rate: int) -> int:
    return next((r for r in MP3_RATES if r <= rate), MP3_RATES[-1])


def fit(audio: np.ndarray, rate: int, fmt: str, budget: int) -> tuple[bytes, str, int, int, list[str]]:
    """Encode within budget, stepping down quality; return data, format, rate, channels and what changed."""
    mp3_ok = "MP3" in sf.available_formats()
    if fmt == "mp3" and not mp3_ok:
        raise HearError("This libsndfile has no MP3 encoder; use format='wav' or 'auto'")
    channels = audio.shape[1]
    ladder: list[tuple[str, int, int]] = []
    if fmt in ("auto", "wav"):
        ladder.append(("wav", rate, channels))
    if fmt in ("auto", "mp3") and mp3_ok:
        ladder.append(("mp3", _mp3_rate(rate), channels))
    if channels > 1:
        if fmt in ("auto", "wav"):
            ladder.append(("wav", rate, 1))
        if fmt in ("auto", "mp3") and mp3_ok:
            ladder.append(("mp3", _mp3_rate(rate), 1))
    for lower in (32000, 24000, 16000):
        if lower < rate:
            ladder.append(("mp3" if fmt != "wav" and mp3_ok else "wav", lower, 1))
    changes: list[str] = []
    for step_fmt, step_rate, step_channels in ladder:
        data = encode(to_channels(resample(audio, rate, step_rate), step_channels), step_rate, step_fmt)
        if len(data) <= budget:
            if step_fmt != ("wav" if fmt == "auto" else fmt):
                changes.append(f"encoded as {step_fmt}")
            if step_rate != rate:
                changes.append(f"resampled {rate} -> {step_rate} Hz")
            if step_channels != channels:
                changes.append("downmixed to mono")
            return data, step_fmt, step_rate, step_channels, changes
    raise HearError(f"Clip of {len(audio) / rate:.1f} s does not fit {budget} bytes even at the lowest quality; "
                    "select a shorter part with start_seconds/duration_seconds")


def prepare(config, items: list[dict], *, fmt: str = "auto", loudness_match: bool = True,
            gap_seconds: float = 0.6, target_lufs: float | None = None, save: bool = True) -> tuple[dict, bytes]:
    """Return (text result, encoded audio bytes). Raises HearError when disabled or impossible."""
    if not enabled():
        raise HearError(f"Native audio output is off. Set {ENV_SWITCH}=on in this MCP server's env only for a "
                        "client whose model accepts audio input (for example Codex with an audio-capable model), "
                        "then restart the client. Text tools such as falcon_listen work without it.")
    labels = set()
    segments = []
    for index, item in enumerate(items):
        label = item.get("label") or (chr(ord("A") + index) if len(items) > 1 else "clip")
        if label in labels:
            raise HearError(f"Duplicate label {label!r}")
        labels.add(label)
        segments.append(Segment(config.audio_path(item["path"]), label, float(item.get("start_seconds") or 0.0),
                                item.get("duration_seconds"), item.get("gain_db")))
    audio, rate, timeline, loudness = assemble(segments, loudness_match=loudness_match, gap_seconds=gap_seconds,
                                               target_lufs=target_lufs)
    seconds = len(audio) / rate
    if seconds > max_seconds():
        raise HearError(f"Clip would be {seconds:.1f} s; the limit is {max_seconds():g} s "
                        f"({ENV_MAX_SECONDS}). Use duration_seconds or fewer files.")
    data, out_fmt, out_rate, out_channels, changes = fit(audio, rate, fmt, max_bytes())
    digest = hashlib.sha256(data).hexdigest()
    saved = None
    if save:
        folder = config.audio_root / "hear"
        folder.mkdir(parents=True, exist_ok=True)
        saved = folder / f"hear-{time.strftime('%Y%m%d-%H%M%S')}-{digest[:8]}.{out_fmt}"
        saved.write_bytes(data)
    result = {"clip": {"format": out_fmt, "mime_type": MIME[out_fmt], "seconds": round(seconds, 3),
                       "sample_rate": out_rate, "channels": out_channels, "bytes": len(data), "sha256": digest,
                       "saved_path": str(saved) if saved else None, "adjustments": changes},
              "timeline": timeline, "loudness": loudness, "limitations": LIMITATIONS,
              "next": ("Listen to the attached audio. Describe what you hear by timeline label and time. Check "
                       "numbers with falcon_listen/falcon_audio_diff, and ask the user before treating your "
                       "impression as their choice.")}
    return result, data


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")
