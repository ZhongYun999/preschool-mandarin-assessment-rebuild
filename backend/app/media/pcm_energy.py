"""Internal-gap and active-frame RMS statistics for 16 kHz mono PCM."""

import math
import struct
import wave

from app.media.audio_inspection import AudioError


def measure_internal_energy(stream, params):
    """Measure RMS in PCM frames and count only gaps enclosed by active frames."""
    rate = 16000
    with wave.open(stream, "rb") as wav:
        if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getcomptype()) != (
            1,
            2,
            rate,
            "NONE",
        ):
            raise AudioError("ACOUSTIC_AUDIO_INVALID")
        frames = wav.getnframes()
        if not frames:
            raise AudioError("ACOUSTIC_AUDIO_INVALID")
        active = active_frames = gap = gaps = 0
        rms_sum = 0.0
        threshold = 32768 * params["active_rms_ratio"]
        window = params["frame_samples"]
        for start in range(0, frames, window):
            length = min(window, frames - start)
            raw = wav.readframes(length)
            if len(raw) != length * 2:
                raise AudioError("ACOUSTIC_AUDIO_INVALID")
            rms = math.sqrt(
                sum(sample * sample for (sample,) in struct.iter_unpack("<h", raw)) / length
            )
            if rms >= threshold:
                if active_frames and gap >= params["long_gap_samples"]:
                    gaps += 1
                gap = 0
                active += length
                active_frames += 1
                rms_sum += rms
            else:
                gap += length
    return {
        "total_samples": frames,
        "active_samples": active,
        "active_frames": active_frames,
        "active_frame_rms_sum": rms_sum,
        "internal_long_low_energy_gap_count": gaps,
    }


def mean_active_frame_dbfs(rms_sum, active_frames):
    return 20 * math.log10(rms_sum / active_frames / 32768) if active_frames else None
