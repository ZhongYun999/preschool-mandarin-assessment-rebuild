"""Immutable audio inputs shared by offline tests."""

from functools import cache

from app.media.audio_inspection import AudioTools
from app.media.audio_normalization import AudioSpec


@cache
def wav_spec(tools: AudioTools, processing_version: str, sample_rate: int) -> AudioSpec:
    # Only fixture construction is cached. Normalization still verifies both binaries.
    return AudioSpec(
        "wav",
        "pcm_s16le",
        sample_rate,
        1,
        processing_version,
        tools.version(),
        tools.version(probe=True),
    )
