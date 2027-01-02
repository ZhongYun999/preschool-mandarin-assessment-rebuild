"""Decode verified recording parts and build one temporary playback WAV."""

import tempfile
import wave
from collections.abc import Iterable
from pathlib import Path

from app.media.audio_inspection import AudioError, AudioTools, verified_copy
from app.media.recording_store import RecordingStore


def merge_recordings(store: RecordingStore, sources: Iterable[tuple[str, str]]) -> bytes:
    tools = AudioTools()
    with tempfile.TemporaryDirectory(prefix="vnext-review-audio-") as directory:
        root = Path(directory)
        source, decoded, output = (root / name for name in ("source", "decoded.pcm", "merged.wav"))
        total = 0
        with wave.open(str(output), "wb") as merged:
            merged.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
            for ref, digest in sources:
                remaining = tools.max_decoded_bytes - total
                if remaining <= 0:
                    raise AudioError("AUDIO_RESOURCE_LIMIT")
                verified_copy(store, ref, digest, source, tools.max_input_bytes)
                with decoded.open("wb") as pcm:
                    result = tools.run(
                        [
                            tools.ffmpeg,
                            "-v",
                            "error",
                            "-xerror",
                            "-protocol_whitelist",
                            "pipe",
                            "-i",
                            "pipe:0",
                            "-map",
                            "0:a:0",
                            "-ac",
                            "2",
                            "-ar",
                            "48000",
                            "-c:a",
                            "pcm_s16le",
                            "-f",
                            "s16le",
                            "-fs",
                            str(remaining),
                            "pipe:1",
                        ],
                        source=source,
                        output=pcm,
                    )
                size = decoded.stat().st_size
                # FFmpeg may exit successfully after stopping at the output limit.
                if size >= remaining:
                    raise AudioError("AUDIO_RESOURCE_LIMIT")
                if result.returncode or not size or size % 4:
                    raise AudioError("AUDIO_TOOL_FAILED")
                total += size
                with decoded.open("rb") as pcm:
                    while chunk := pcm.read(1024 * 1024):
                        merged.writeframesraw(chunk)
        return output.read_bytes()
