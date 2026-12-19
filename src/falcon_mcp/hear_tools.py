"""falcon_hear: deliver renders as MCP audio content to clients whose model accepts audio input."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated, Any, Literal

from mcp.types import AudioContent, CallToolResult, TextContent
from pydantic import BaseModel, ConfigDict, Field

from . import audition as au
from . import hear
from .result_scope import declare

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

declare("falcon_hear", "audio_file_analysis", ["encoded_clip"],
        ["model_received_audio", "perceptual_quality"],
        note="Only sends audio when FALCON_MCP_AUDIO_OUTPUT=on; whether the client passed it on is not visible here.")


class HearItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=1024, description="Audio under FALCON_AUDIO_ROOT (WAV/FLAC/AIFF/OGG)")
    label: str | None = Field(default=None, min_length=1, max_length=40,
                              description="Name in the timeline; default A, B, C ... (or 'clip' for one file)")
    start_seconds: float = Field(default=0.0, ge=0, le=hear.MAX_SOURCE_SECONDS)
    duration_seconds: float | None = Field(default=None, gt=0, le=hear.MAX_SOURCE_SECONDS)
    gain_db: float | None = Field(default=None, ge=-48, le=24,
                                  description="Fixed gain; overrides loudness matching for this item")


def register_hear(mcp, config, audit) -> None:
    from .audition_tools import load_session

    def audition_items(audition_id: str) -> list[dict]:
        session = load_session(config, audition_id)
        rows = au.public_view(session)["candidates"]
        return [{"path": row["audition_path"], "label": row["label"]} for row in rows]

    @mcp.tool(annotations=READ)
    async def falcon_hear(
        items: Annotated[list[HearItem], Field(max_length=8)] | None = None,
        audition_id: Annotated[str, Field(pattern=au.ID_PATTERN)] | None = None,
        format: Literal["auto", "wav", "mp3"] = "auto",
        loudness_match: bool = True,
        gap_seconds: Annotated[float, Field(ge=0, le=5)] = 0.6,
        target_lufs: Annotated[float, Field(ge=-60, le=-6)] | None = None,
    ) -> Annotated[CallToolResult, dict[str, Any]]:
        """Send audio itself to a model that can hear (opt-in: FALCON_MCP_AUDIO_OUTPUT=on).

        Returns a text block (timeline, levels, encoding) and one audio block. Several items are joined into
        one clip, A, gap, B, ..., loudness matched to the quietest by default, so the model compares them back
        to back; the timeline gives each label's clip_start/clip_end. Trim long files with start_seconds and
        duration_seconds. audition_id plays an existing falcon_audition_create session (already matched,
        blind labels kept). format auto sends 16-bit WAV and steps down (MP3, mono, lower rate) only to fit
        the size limit, listing every change in clip.adjustments. Use falcon_listen and falcon_audio_diff for
        numbers; use this for how it sounds. If the switch is off the call fails with how to enable it: do
        not enable it for a model without audio input.
        """
        if (items is None) == (audition_id is None):
            raise ValueError("Provide either items or audition_id")
        if audition_id is not None:
            chosen = await asyncio.to_thread(audition_items, audition_id)
            match = False
        else:
            chosen = [item.model_dump() for item in items]
            match = loudness_match
        if not chosen:
            raise ValueError("Nothing to play")
        result, data = await asyncio.to_thread(
            hear.prepare, config, chosen, fmt=format, loudness_match=match, gap_seconds=gap_seconds,
            target_lufs=target_lufs)
        if audition_id is not None:
            result["audition_id"] = audition_id
        audit.event("hear", files=len(chosen), seconds=result["clip"]["seconds"], bytes=result["clip"]["bytes"],
                    format=result["clip"]["format"])
        audio = AudioContent(type="audio", data=hear.b64(data), mimeType=result["clip"]["mime_type"])
        text = TextContent(type="text", text=json.dumps(result, indent=2, default=str))
        return CallToolResult(content=[text, audio], structuredContent=result)
