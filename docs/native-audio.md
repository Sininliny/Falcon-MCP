# Native audio for models that can hear

Falcon MCP was built for agents that cannot hear: they judge renders through numbers and words
(`falcon_listen`, `falcon_audio_diff`, `falcon_match_target`, auditions). Some models now accept audio
input directly. For those, `falcon_hear` sends the render itself as an MCP audio content block, so the
model can listen to it. The text tools stay: they give the numbers (pitch, LUFS, envelope, spectra) that
an ear cannot state precisely, and they work for every client.

## Turn it on (opt-in)

Audio output is off by default. Set `FALCON_MCP_AUDIO_OUTPUT=on` in the env of one MCP client entry, and
only for a client whose model accepts audio input. Some clients break the whole conversation when an
audio block reaches a model without audio input: every later turn fails, even text-only ones (reported
for Codex desktop, openai/codex#62212). Claude Desktop does not need it.

- Windows installer: `install-windows.cmd -CodexAudio on` sets it in the Codex entry only;
  `-CodexAudio off` removes it. Without the switch an existing value is kept.
- By hand (Codex `config.toml`):

  ```toml
  [mcp_servers.falcon.env]
  FALCON_MCP_AUDIO_OUTPUT = "on"
  ```

Restart the client after changing it. `falcon_capabilities` shows `native_audio.enabled`.

Optional limits: `FALCON_MCP_AUDIO_MAX_BYTES` (encoded clip size, default 4 MiB, which is about 5.3 MiB
as base64; some clients cap one message at 8 MiB) and `FALCON_MCP_AUDIO_MAX_SECONDS` (default 120 s).

## `falcon_hear`

- `items`: up to 8 files under `FALCON_AUDIO_ROOT` (WAV/FLAC/AIFF/OGG), each with optional `label`,
  `start_seconds`, `duration_seconds` and `gain_db`. Several items become one clip: A, gap, B, ...
  The result's `timeline` gives each label's `clip_start` and `clip_end`, source range and level.
- `loudness_match` (default on for several items): gains to the quietest by integrated LUFS (RMS for
  very short files), the same plan as auditions, so a louder candidate does not win by level. A single
  file keeps its level unless `target_lufs` is given. The clip is lowered if a peak would pass -1 dBFS.
- `audition_id`: plays an existing `falcon_audition_create` session (files already matched; blind
  labels stay hidden).
- `format`: `auto` (default) sends 16-bit WAV at the source rate (capped at 48 kHz). Only if the clip is
  over the size limit does it step down: MP3, mono, then lower rates. Every change is listed in
  `clip.adjustments`. `wav` or `mp3` force a format.
- The encoded clip is also saved under `<audio root>/hear/` with its sha256, so a judgment can be traced
  to the exact bytes.

The result is one text block (also as structured content, with `result_scope`) and one audio block.

## How an agent should use it

1. Render a fixed test as before (same notes, velocity, length, controls).
2. Run `falcon_listen` or `falcon_audio_diff` for numbers and technical faults (clipping, clicks, wrong
   octave, truncated tail).
3. Call `falcon_hear` with before and after (or the audition) to judge character: brightness, body,
   attack feel, movement, realism. Refer to what you heard by timeline label and time.
4. Report both: what the numbers say and what you heard. Where they disagree, say so.
5. Your impression is not the user's choice. Record auditions with `decided_by="agent"` unless the user
   picked. If the result has no audio block, or your model cannot hear, do not claim to have listened.

## Limits

- The server cannot see whether the client passed the audio on to the model (`result_scope` lists
  `model_received_audio` as unchecked).
- MP3, mono or lower rates can hide air, noise and aliasing; check `clip.adjustments`.
- A model's listening is not calibrated like a meter. Use numbers for tuning, levels and timing.
