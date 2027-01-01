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


def energy_metrics(stats):
    frames, active = stats["total_samples"], stats["active_samples"]
    return {
        "audio_duration_seconds": frames / 16000,
        "energy_active_duration_seconds": active / 16000,
        "energy_active_ratio": active / frames,
        "mean_active_frame_rms_dbfs": mean_active_frame_dbfs(
            stats["active_frame_rms_sum"], stats["active_frames"]
        ),
        "internal_long_low_energy_gap_count": stats["internal_long_low_energy_gap_count"],
    }


def valid_energy_stats(segment, params):
    total = segment["total_samples"]
    active = segment["active_samples"]
    frames = segment["active_frames"]
    rms_sum = segment["active_frame_rms_sum"]
    gaps = segment["internal_long_low_energy_gap_count"]
    if (
        any(type(value) is not int for value in (total, active, frames, gaps))
        or total <= 0
        or not 0 <= active <= total
        or not 0 <= gaps * params["long_gap_samples"] <= total - active
        or type(rms_sum) not in (int, float)
        or not math.isfinite(rms_sum)
    ):
        return False
    if not frames:
        return active == gaps == rms_sum == 0
    window = params["frame_samples"]
    tail = total % window
    threshold = params["active_rms_ratio"] * 32768
    rms = rms_sum / frames
    return (
        frames > gaps
        and (active == frames * window or (tail > 0 and active == (frames - 1) * window + tail))
        and (rms >= threshold or math.isclose(rms, threshold, rel_tol=1e-9))
        and rms <= 32768
    )
