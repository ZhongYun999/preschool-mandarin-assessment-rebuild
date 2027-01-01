"""Full-turn local Dialogue acoustic measurements."""

from app.evaluation import qa_acoustic_contract as qa
from app.media.audio_normalization import processing_identity
from app.media.pcm_energy import energy_metrics, valid_energy_stats

SOURCE = "local-dialogue-acoustic"
VERSION = "1"
ALGORITHM = "dialogue-energy-pcm-v1"
CONTRACT = {"source": SOURCE, "version": VERSION}
PARAMETERS = {**qa.PARAMETERS, "algorithm": ALGORITHM}


def valid_parameters(params):
    return (
        isinstance(params, dict)
        and params.get("algorithm") == ALGORITHM
        and qa.valid_parameters({**params, "algorithm": qa.ALGORITHM})
    )


def valid_payload(payload, params, identities=None):
    if (
        not isinstance(payload, dict)
        or set(payload) != {"contract", "turns"}
        or payload["contract"] != CONTRACT
        or not valid_parameters(params)
        or not isinstance(payload["turns"], list)
        or not payload["turns"]
        or (identities is not None and len(payload["turns"]) != len(identities))
    ):
        return False
    try:
        for index, turn in enumerate(payload["turns"]):
            if not _valid_turn(turn, index + 1, params):
                return False
            if identities is not None:
                identity = identities[index]
                evidence = turn["audio_evidence"]
                if (
                    turn["turn_id"] != identity["turn_id"]
                    or turn["position"] != identity["position"]
                    or evidence["recording_id"] != identity["recording_id"]
                    or evidence["original_sha256"] != identity["sha256"]
                ):
                    return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return True


def _valid_turn(turn, position, params):
    if not isinstance(turn, dict) or set(turn) != {
        "turn_id",
        "position",
        "stats",
        "metrics",
        "audio_evidence",
    }:
        return False
    stats, metrics, evidence = turn["stats"], turn["metrics"], turn["audio_evidence"]
    return (
        isinstance(turn["turn_id"], str)
        and bool(turn["turn_id"].strip())
        and type(turn["position"]) is int
        and turn["position"] == position
        and isinstance(stats, dict)
        and set(stats)
        == {
            "total_samples",
            "active_samples",
            "active_frames",
            "active_frame_rms_sum",
            "internal_long_low_energy_gap_count",
        }
        and valid_energy_stats(stats, params)
        and qa.valid_metrics(metrics)
        and metrics == energy_metrics(stats)
        and qa.valid_audio_evidence(evidence)
        and evidence["audio_spec"] == params["audio_spec"]
        and evidence["processing_id"]
        == processing_identity(evidence["original_sha256"], params["audio_spec"])
    )


def review_recommendation(payload):
    return any(qa.review_recommendation(turn) for turn in payload["turns"])
