"""Frozen, full-submission acoustic measurement contract, independent of ASR."""

import math

from app.evaluation.speaking_asr_contract import valid_consumption as valid_audio_consumption
from app.media.audio_normalization import AudioSpec
from app.media.pcm_energy import mean_active_frame_dbfs

SOURCE = "local-speaking-acoustic"
VERSION = "1"
ALGORITHM = "energy-pcm-v1"
SCHEMA = "speaking-acoustic-metrics-v1"
VERSION_V2 = "2"
ALGORITHM_V2 = "speaking-energy-pcm-v2"
SCHEMA_V2 = "speaking-acoustic-metrics-v2"
CONTRACTS = ((SOURCE, VERSION), (SOURCE, VERSION_V2))
SAMPLE_RATE = 16000


def valid_parameters(params, version=VERSION):
    if (SOURCE, version) not in CONTRACTS:
        return False
    if not isinstance(params, dict) or set(params) != {
        "audio_spec",
        "processing_version",
        "algorithm",
        "frame_samples",
        "active_rms_ratio",
        "long_gap_samples",
    }:
        return False
    try:
        spec = AudioSpec(**params["audio_spec"])
    except (TypeError, ValueError):
        return False
    return (
        spec.container == "wav"
        and spec.codec == "pcm_s16le"
        and spec.sample_rate == 16000
        and spec.channels == 1
        and params["processing_version"] == spec.processing_version
        and params["algorithm"] == (ALGORITHM if version == VERSION else ALGORITHM_V2)
        and type(params["frame_samples"]) is int
        and params["frame_samples"] == 320
        and type(params["active_rms_ratio"]) is float
        and params["active_rms_ratio"] == 0.01
        and type(params["long_gap_samples"]) is int
        and params["long_gap_samples"] == 24000
    )


def valid_consumption(source, consumption, requirement, upstream, payload):
    return (
        valid_parameters(requirement.get("parameters"), requirement.get("version"))
        and valid_audio_consumption(
            source, consumption, requirement, upstream, payload, original_audio_type="audio/wav"
        )
        and consumption["segment_ids"] == [segment["segment_id"] for segment in source["segments"]]
        and all(item["media_type"] == "audio/wav" for item in consumption["audio_inputs"])
    )


_STATS = {
    "total_samples",
    "active_samples",
    "active_frames",
    "active_frame_rms_sum",
    "internal_long_low_energy_gap_count",
}


def aggregate_v2(segments):
    totals = {key: sum(segment[key] for segment in segments) for key in _STATS}
    duration = totals["total_samples"] / SAMPLE_RATE
    return {
        **totals,
        "segment_count": len(segments),
        "total_audio_duration_seconds": duration,
        "total_energy_active_duration_seconds": totals["active_samples"] / SAMPLE_RATE,
        "overall_energy_active_ratio": totals["active_samples"] / totals["total_samples"],
        "mean_active_frame_rms_dbfs": mean_active_frame_dbfs(
            totals["active_frame_rms_sum"], totals["active_frames"]
        ),
        "internal_long_low_energy_gap_density": (
            totals["internal_long_low_energy_gap_count"] / max(duration, 1)
        ),
    }


def _valid_stats(segment, params):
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


def valid_v2_payload(payload, requirement, source, consumption):
    """Validate v2 metrics and their linkage to the frozen full-segment consumption."""
    try:
        if (
            (requirement.get("source"), requirement.get("version")) != (SOURCE, VERSION_V2)
            or set(payload)
            != {
                "schema",
                "submission_id",
                "speaking_source_sha256",
                "contract",
                "algorithm",
                "audio_spec",
                "segments",
                "aggregate",
            }
            or payload["schema"] != SCHEMA_V2
            or payload["algorithm"] != ALGORITHM_V2
            or payload["contract"] != {"source": SOURCE, "version": VERSION_V2}
            or payload["submission_id"] != source["submission_id"]
            or payload["speaking_source_sha256"] != source["sha256"]
            or payload["audio_spec"] != requirement["parameters"]["audio_spec"]
            or not valid_consumption(source, consumption, requirement, None, None)
        ):
            return False

        segments = payload["segments"]
        if not isinstance(segments, list) or len(segments) != len(source["segments"]):
            return False
        identity = {"segment_id", "recording_id", "position", "processing_version"}
        for segment, item, original in zip(
            segments, consumption["audio_inputs"], source["segments"], strict=True
        ):
            if (
                set(segment) != identity | _STATS | {"original_sha256", "input_sha256"}
                or any(segment[key] != item[key] for key in identity)
                or type(segment["position"]) is not int
                or segment["original_sha256"] != original["sha256"]
                or segment["input_sha256"] != item["sha256"]
                or not _valid_stats(segment, requirement["parameters"])
            ):
                return False

        aggregate = payload["aggregate"]
        return (
            isinstance(aggregate, dict)
            and not any(type(value) is bool for value in aggregate.values())
            and aggregate == aggregate_v2(segments)
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def diagnostic_conditions(aggregate):
    """Return the short-activity flag and the count of other v2 conditions."""
    total = aggregate["total_samples"]
    active = aggregate["active_samples"]
    rms = aggregate["mean_active_frame_rms_dbfs"]
    gaps = aggregate["internal_long_low_energy_gap_count"]
    conditions = (
        4 * active < total,
        rms is not None and (rms < -42 or rms > -6),
        # Compare G / max(T, 1) with 3/20 without rounding the measured duration.
        20 * SAMPLE_RATE * gaps >= 3 * max(total, SAMPLE_RATE),
    )
    return active < 5600, sum(conditions)


def review_recommendation(payload):
    short, count = diagnostic_conditions(payload["aggregate"])
    return short or count >= 2
