"""Frozen QA energy measurements and diagnostic review conditions."""

import math
import re

from app.media.audio_normalization import AudioSpec

SOURCE = "local-qa-acoustic"
VERSION = "1"
ALGORITHM = "qa-energy-pcm-v1"
CONTRACT = {"source": SOURCE, "version": VERSION}
SAMPLE_RATE = 16000
PARAMETERS = {
    "algorithm": ALGORITHM,
    "frame_samples": 320,
    "active_rms_ratio": 0.01,
    "long_gap_samples": 24000,
}
METRIC_KEYS = {
    "audio_duration_seconds",
    "energy_active_duration_seconds",
    "energy_active_ratio",
    "mean_active_frame_rms_dbfs",
    "internal_long_low_energy_gap_count",
}


def valid_parameters(params):
    if not isinstance(params, dict) or set(params) != PARAMETERS.keys() | {"audio_spec"}:
        return False
    if any(
        type(params[key]) is not type(value) or params[key] != value
        for key, value in PARAMETERS.items()
    ):
        return False
    try:
        spec = AudioSpec(**params["audio_spec"])
    except (TypeError, ValueError):
        return False
    return (spec.container, spec.codec, spec.sample_rate, spec.channels) == (
        "wav",
        "pcm_s16le",
        SAMPLE_RATE,
        1,
    ) and all(
        isinstance(value, str) and value.strip()
        for value in (spec.processing_version, spec.ffmpeg_version, spec.ffprobe_version)
    )


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def valid_metrics(metrics):
    if not isinstance(metrics, dict) or set(metrics) != METRIC_KEYS:
        return False
    duration = metrics["audio_duration_seconds"]
    active = metrics["energy_active_duration_seconds"]
    ratio = metrics["energy_active_ratio"]
    rms = metrics["mean_active_frame_rms_dbfs"]
    gaps = metrics["internal_long_low_energy_gap_count"]
    gap_seconds = PARAMETERS["long_gap_samples"] / SAMPLE_RATE
    return (
        all(_finite(value) for value in (duration, active, ratio))
        and duration > 0
        and 0 <= active <= duration
        and 0 <= ratio <= 1
        and math.isclose(ratio, active / duration, rel_tol=1e-12, abs_tol=0)
        and type(gaps) is int
        and 0 <= gaps <= (duration - active + 1e-12) / gap_seconds
        and ((rms is None and gaps == 0) if active == 0 else (_finite(rms) and rms <= 0))
    )


def diagnostic_conditions(metrics):
    """Return the short-activity flag and the number of other acoustic conditions."""
    rms = metrics["mean_active_frame_rms_dbfs"]
    conditions = (
        metrics["energy_active_ratio"] < 0.25,
        rms is not None and (rms < -42 or rms > -6),
        metrics["internal_long_low_energy_gap_count"] >= 4,
    )
    return metrics["energy_active_duration_seconds"] < 0.35, sum(conditions)


def review_recommendation(payload):
    short, count = diagnostic_conditions(payload["metrics"])
    return short or count >= 2


def valid_payload(payload):
    if (
        not isinstance(payload, dict)
        or set(payload) != {"contract", "metrics", "audio_evidence"}
        or payload["contract"] != CONTRACT
        or not valid_metrics(payload["metrics"])
    ):
        return False
    return valid_audio_evidence(payload["audio_evidence"])


def valid_audio_evidence(evidence):
    return (
        isinstance(evidence, dict)
        and set(evidence)
        == {
            "recording_id",
            "original_sha256",
            "normalized_sha256",
            "processing_id",
            "reused_original",
            "audio_spec",
        }
        and isinstance(evidence["recording_id"], str)
        and bool(evidence["recording_id"])
        and all(
            isinstance(evidence[key], str) and re.fullmatch(r"[0-9a-f]{64}", evidence[key])
            for key in ("original_sha256", "normalized_sha256", "processing_id")
        )
        and type(evidence["reused_original"]) is bool
        and (
            not evidence["reused_original"]
            or evidence["original_sha256"] == evidence["normalized_sha256"]
        )
        and valid_parameters({**PARAMETERS, "audio_spec": evidence["audio_spec"]})
    )
