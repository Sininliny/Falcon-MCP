"""falcon_hear: opt-in native audio delivery (clip assembly, loudness matching, size budget, MCP content)."""

import base64
import io
import json

import numpy as np
import pytest
import soundfile as sf
from mcp.types import AudioContent, CallToolResult, TextContent

from falcon_mcp import hear

RATE = 48000


def tone(freq=220.0, seconds=1.0, amp=0.2, rate=RATE, channels=2):
    t = np.arange(int(seconds * rate)) / rate
    mono = (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)
    return np.repeat(mono[:, None], channels, axis=1)


@pytest.fixture
def files(config):
    root = config.audio_root
    root.mkdir(parents=True, exist_ok=True)
    sf.write(root / "loud.wav", tone(amp=0.5), RATE, "FLOAT")
    sf.write(root / "quiet.wav", tone(330, amp=0.05), RATE, "FLOAT")
    sf.write(root / "long.wav", tone(seconds=20, amp=0.3), RATE, "FLOAT")
    sf.write(root / "hi.wav", tone(seconds=1, amp=0.3, rate=96000), 96000, "FLOAT")
    return root


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(hear.ENV_SWITCH, "on")
    monkeypatch.delenv(hear.ENV_MAX_BYTES, raising=False)
    monkeypatch.delenv(hear.ENV_MAX_SECONDS, raising=False)


def test_off_by_default_explains_switch(config, files, monkeypatch):
    monkeypatch.delenv(hear.ENV_SWITCH, raising=False)
    assert not hear.enabled()
    with pytest.raises(hear.HearError, match="FALCON_MCP_AUDIO_OUTPUT=on"):
        hear.prepare(config, [{"path": "loud.wav"}])


def test_single_clip_is_wav_with_level_kept(config, files, on):
    result, data = hear.prepare(config, [{"path": "loud.wav"}])
    clip = result["clip"]
    assert clip["format"] == "wav" and clip["mime_type"] == "audio/wav" and clip["adjustments"] == []
    assert clip["sample_rate"] == RATE and clip["channels"] == 2 and clip["bytes"] == len(data)
    decoded, rate = sf.read(io.BytesIO(data))
    assert rate == RATE and abs(np.max(np.abs(decoded)) - 0.5) < 0.01  # Single file: level unchanged.
    assert result["timeline"][0]["label"] == "clip" and not result["loudness"]["matched"]
    assert result["clip"]["saved_path"].endswith(".wav")


def test_ab_clip_is_matched_and_timed(config, files, on):
    result, data = hear.prepare(config, [{"path": "loud.wav"}, {"path": "quiet.wav"}], gap_seconds=0.5)
    a, b = result["timeline"]
    assert (a["label"], b["label"]) == ("A", "B")
    assert a["clip_start"] == 0 and a["clip_end"] == 1.0 and b["clip_start"] == 1.5 and b["clip_end"] == 2.5
    assert result["loudness"]["matched"] and a["gain_db"] < -15 and abs(b["gain_db"]) < 0.01
    decoded, rate = sf.read(io.BytesIO(data))
    seg_a, seg_b = decoded[: rate], decoded[int(1.5 * rate): int(2.5 * rate)]
    rms = [float(np.sqrt(np.mean(s ** 2))) for s in (seg_a, seg_b)]
    assert abs(20 * np.log10(rms[0] / rms[1])) < 1.0
    assert np.max(np.abs(decoded[rate + 100: int(1.5 * rate) - 100])) < 1e-4  # Silent gap.


def test_trim_resample_and_budget_ladder(config, files, on, monkeypatch):
    result, _ = hear.prepare(config, [{"path": "long.wav", "start_seconds": 2, "duration_seconds": 3}])
    entry = result["timeline"][0]
    assert entry["source_start"] == 2 and entry["source_end"] == 5 and result["clip"]["seconds"] == 3
    result, _ = hear.prepare(config, [{"path": "hi.wav"}])
    assert result["clip"]["sample_rate"] == 48000 and result["timeline"][0]["source_rate"] == 96000
    monkeypatch.setenv(hear.ENV_MAX_BYTES, str(400 * 1024))
    result, data = hear.prepare(config, [{"path": "long.wav", "duration_seconds": 10}])
    assert len(data) <= 400 * 1024 and result["clip"]["adjustments"]
    monkeypatch.setenv(hear.ENV_MAX_SECONDS, "5")
    with pytest.raises(hear.HearError, match="limit is 5"):
        hear.prepare(config, [{"path": "long.wav"}])


def test_paths_stay_in_audio_root(config, files, on, tmp_path):
    outside = tmp_path / "outside.wav"
    sf.write(outside, tone(), RATE)
    with pytest.raises(ValueError, match="FALCON_AUDIO_ROOT"):
        hear.prepare(config, [{"path": str(outside)}])


async def test_tool_returns_text_and_audio_blocks(config, files, on):
    from falcon_mcp.server import create_server

    manager = create_server(config)._tool_manager
    result = await manager.call_tool("falcon_hear", {"items": [{"path": "loud.wav", "label": "old"},
                                                               {"path": "quiet.wav", "label": "new"}]},
                                     convert_result=True)
    assert isinstance(result, CallToolResult)
    text, audio = result.content
    assert isinstance(text, TextContent) and isinstance(audio, AudioContent)
    assert audio.mimeType == "audio/wav"
    assert sf.read(io.BytesIO(base64.b64decode(audio.data)))[1] == RATE
    shown = json.loads(text.text)
    assert "result_scope" in shown and result.structuredContent["result_scope"]["env"] == "audio_file_analysis"
    assert [t["label"] for t in shown["timeline"]] == ["old", "new"]
    assert audio.data[:64] not in text.text  # Audio bytes are not duplicated as text.
    assert len(text.text) < 20000


async def test_tool_needs_one_source_and_reports_capability(config, files, on):
    from falcon_mcp.server import create_server

    manager = create_server(config)._tool_manager
    with pytest.raises(Exception, match="either items or audition_id"):
        await manager.call_tool("falcon_hear", {}, convert_result=True)
    caps = await manager.call_tool("falcon_capabilities", {}, convert_result=False)
    assert caps["native_audio"]["enabled"] and caps["native_audio"]["tool"] == "falcon_hear"
