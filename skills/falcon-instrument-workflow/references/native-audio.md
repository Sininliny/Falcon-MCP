---
read_when: When your model can hear audio input and falcon_hear is enabled, or before claiming you listened to a render.
---

# Native audio (models that can hear)

- `falcon_hear(items=[{path, label?, start_seconds?, duration_seconds?}])` returns a text block (timeline,
  levels, encoding) and an audio block. Several items are joined A, gap, B with loudness matched to the
  quietest; `audition_id` plays an audition session. Read `timeline` to map what you hear to labels.
- It works only when the server env has `FALCON_MCP_AUDIO_OUTPUT=on`. If the call says it is off, keep
  using the text workflow. Never ask to enable it for a model without audio input: in some clients that
  breaks the whole conversation.
- Keep the numbers: run `falcon_listen`/`falcon_audio_diff` for pitch, levels, envelope and faults, and use
  hearing for character (brightness, body, attack feel, movement, realism). Report both, and say where
  they disagree.
- Check `clip.adjustments`: MP3, mono or a lower rate can hide air, noise and aliasing.
- No audio block in the result, or a model that cannot hear: do not say you listened.
- Your impression is not the user's choice: record auditions with `decided_by="agent"` unless they picked.
