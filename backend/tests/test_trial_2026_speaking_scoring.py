import json
from copy import deepcopy

import pytest
from test_speaking_acoustic import params
from test_speaking_text_evaluation import RESULT
from test_speaking_text_providers import requirement as text_requirement
from test_trial_2026_paper_scoring import make_paper

from app.evaluation import speaking_acoustic_contract as acoustic
from app.evaluation import speaking_asr_contract, speaking_qwen_contract, speaking_text_contract
from app.media.audio_inspection import AudioTools
from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import apply_speaking_override, score_speaking

CONTEXT = {"task_type": "speaking"}
MAX_BANDS = {
    **RESULT,
    "content_coherence_score": 2,
    "vocabulary_grammar_score": 1,
    "expression_naturalness_score": 1,
}


def acoustic_requirement(version=acoustic.VERSION_V2):
    config = params(AudioTools())
    if version == acoustic.VERSION_V2:
        config["algorithm"] = acoustic.ALGORITHM_V2
    return {"source": acoustic.SOURCE, "version": version, "parameters": config}


def evidence(provider="dashscope", bands=None, helps=0):
    requirement = acoustic_requirement()
    spec = requirement["parameters"]["audio_spec"]
    segments = [
        {
            "segment_id": f"segment-{i}",
            "recording_id": f"recording-{i}",
            "position": i,
            "sha256": str(i) * 64,
            "storage_ref": f"recording/{i}",
            "media_type": "audio/wav",
        }
        for i in (1, 2)
    ]
    source = {"submission_id": "fixture", "sha256": "a" * 64, "segments": segments}
    inputs = {
        "speaking_source": source,
        "dependencies": {
            "speaking_consumption": {
                "segment_ids": [segment["segment_id"] for segment in segments],
                "audio_inputs": [
                    {**segment, "processing_version": spec["processing_version"]}
                    for segment in segments
                ],
                "derived_recordings": [],
            }
        },
    }
    base = {"submission_id": source["submission_id"], "speaking_source_sha256": source["sha256"]}
    asr_identity = {
        "source": speaking_qwen_contract.SOURCE,
        "version": speaking_qwen_contract.VERSION,
    }
    asr = {
        "requirement": {
            **asr_identity,
            "parameters": {
                "processing_version": spec["processing_version"],
                "provider": "dashscope",
                "model": speaking_qwen_contract.MODEL,
                "confirmed_no_text": False,
            },
        },
        "input_refs": inputs,
        "provider": "dashscope",
        "model": speaking_qwen_contract.MODEL,
        "payload": {
            **base,
            "schema": speaking_asr_contract.SCHEMA,
            "contract": asr_identity,
            "segments": [
                {
                    **{k: segment[k] for k in ("segment_id", "recording_id", "position")},
                    "status": "TEXT",
                    "text": "合成转写",
                    "input_sha256": segment["sha256"],
                    "processing_version": spec["processing_version"],
                }
                for segment in segments
            ],
        },
    }
    segment_metrics = [
        {
            **{k: segment[k] for k in ("segment_id", "recording_id", "position")},
            "processing_version": spec["processing_version"],
            "original_sha256": segment["sha256"],
            "input_sha256": segment["sha256"],
            "total_samples": 6400,
            "active_samples": 6400,
            "active_frames": 20,
            "active_frame_rms_sum": 40000.0,
            "internal_long_low_energy_gap_count": 0,
        }
        for segment in segments
    ]
    local = {
        "requirement": requirement,
        "input_refs": inputs,
        "payload": {
            **base,
            "schema": acoustic.SCHEMA_V2,
            "algorithm": acoustic.ALGORITHM_V2,
            "contract": {"source": acoustic.SOURCE, "version": acoustic.VERSION_V2},
            "segments": segment_metrics,
            "aggregate": acoustic.aggregate_v2(segment_metrics),
            "audio_spec": spec,
        },
    }
    req = text_requirement(provider)
    text = {
        "requirement": req,
        "payload": {
            "evaluation": MAX_BANDS if bands is None else bands,
            "business_contract": {"source": speaking_text_contract.SOURCE, "version": "1"},
            "execution_contract": {"source": req["source"], "version": req["version"]},
        },
    }
    facts = {
        "segments": [{**s, "duration_seconds": 0.4} for s in segments],
        "delivered_help": [{"help_request_id": f"help-{i}"} for i in range(helps)],
        "effective_help_count": helps,
        "total_duration_seconds": 0.8,
    }
    return deepcopy(([asr, text, local], facts))


@pytest.mark.parametrize("provider", ["dashscope", "deepseek"])
@pytest.mark.parametrize(
    ("helps", "expression"), [(0, 1), (1, 0.75), (2, 0.5), (3, 0.25), (4, 0.25), (100, 0.25)]
)
def test_full_scores_and_capped_help_deduction(provider, helps, expression):
    raw, facts = evidence(provider=provider, helps=helps)
    result = score_speaking(CONTEXT, raw[::-1], facts)
    assert result["score"] == 4 + expression
    assert result["dimensions"] == {
        "content_coherence_score": 2,
        "speech_clarity_fluency_score": 1,
        "vocabulary_grammar_score": 1,
        "expression_naturalness_independence_score": expression,
    }
    assert result["support"] == {
        "effective_help_count": helps,
        "base_expression_naturalness_score": 1,
        "applied_deduction": 1 - expression,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        (field, band)
        for field, bands in speaking_text_contract.BANDS.items()
        for band in sorted(bands)
    ],
)
def test_preserves_all_text_bands_without_help(field, value):
    raw, facts = evidence(bands={**MAX_BANDS, field: value})
    assert score_speaking(CONTEXT, raw, facts)["score"] == 5 - MAX_BANDS[field] + value


@pytest.mark.parametrize(
    ("base", "count", "adopted"), [(0.5, 1, 0.25), (0.5, 5, 0.25), (0.25, 5, 0.25)]
)
def test_lower_original_expression_bands(base, count, adopted):
    raw, facts = evidence(bands={**MAX_BANDS, "expression_naturalness_score": base}, helps=count)
    assert (
        score_speaking(CONTEXT, raw, facts)["dimensions"][
            "expression_naturalness_independence_score"
        ]
        == adopted
    )


@pytest.mark.parametrize(
    ("count", "delivery"),
    [
        (True, [{}]),
        (-1, []),
        ("0", []),
        (0.0, []),
        (1, []),
        (0, None),
        (1, [{}]),
        (1, [{"help_request_id": " "}]),
        (2, [{"help_request_id": "dup"}, {"help_request_id": "dup"}]),
    ],
)
def test_rejects_malformed_frozen_help(count, delivery):
    raw, facts = evidence()
    facts.update(effective_help_count=count, delivered_help=delivery)
    with pytest.raises(ValueError, match="求助"):
        score_speaking(CONTEXT, raw, facts)


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "duplicate",
        "both_providers",
        "v1",
        "wrong_asr",
        "wrong_text_execution",
        "wrong_text_business",
        "text_no_evidence",
        "text_invalid_band",
        "asr_no_text",
        "asr_missing_segment",
        "asr_not_entire_submission",
        "asr_reordered",
        "acoustic_missing_segment",
        "acoustic_wrong_source",
        "acoustic_bad_metric",
    ],
)
def test_rejects_invalid_or_incomplete_evidence(damage):
    raw, facts = evidence()
    asr, text, local = raw
    if damage == "missing":
        raw.pop()
    elif damage == "duplicate":
        raw[1] = asr
    elif damage == "both_providers":
        raw[2] = evidence(provider="deepseek")[0][1]
    elif damage == "v1":
        local["requirement"]["version"] = "1"
    elif damage == "wrong_asr":
        asr["requirement"]["source"] = "dashscope-qwen3-asr"
    elif damage == "wrong_text_execution":
        text["payload"]["execution_contract"]["version"] = "2"
    elif damage == "wrong_text_business":
        text["payload"]["business_contract"]["source"] = "qa-text-evaluation"
    elif damage == "text_no_evidence":
        text["payload"]["evaluation"] = {"status": "INSUFFICIENT_EVIDENCE", "reasons": ["无"]}
    elif damage == "text_invalid_band":
        text["payload"]["evaluation"]["content_coherence_score"] = 0.75
    elif damage == "asr_no_text":
        for segment in asr["payload"]["segments"]:
            segment.update(status="NO_TEXT", text=None)
    elif damage == "asr_missing_segment":
        asr["payload"]["segments"].pop()
    elif damage == "asr_not_entire_submission":
        facts["segments"].append({**facts["segments"][0], "segment_id": "missing"})
    elif damage == "asr_reordered":
        asr["payload"]["segments"].reverse()
    elif damage == "acoustic_missing_segment":
        local["payload"]["segments"].pop()
    elif damage == "acoustic_wrong_source":
        local["payload"]["speaking_source_sha256"] = "wrong"
    else:
        local["payload"]["segments"][0]["active_samples"] = float("nan")
    with pytest.raises(ValueError):
        score_speaking(CONTEXT, raw, facts)


@pytest.mark.parametrize("value", [0, 5, 3.123456789])
def test_override_accepts_exact_value(value):
    assert apply_speaking_override(CONTEXT, {}, value) == {"score": value}


@pytest.mark.parametrize("value", [True, "5", -0.1, 5.01, float("inf"), float("nan"), None])
def test_override_rejects_invalid_value(value):
    with pytest.raises(ValueError, match="override_value"):
        apply_speaking_override(CONTEXT, {}, value)


def test_only_frozen_help_changes_adopted_score_and_paper_total():
    raw, facts = evidence(helps=2)
    automatic = score_speaking(CONTEXT, raw, facts)
    facts.update(replay_count=200, total_duration_seconds=0.8, minimum_duration_seconds=30)
    before = deepcopy((raw, facts, automatic))
    assert score_speaking(CONTEXT, raw, facts) == automatic
    assert json.loads(json.dumps(automatic, allow_nan=False)) == automatic
    paper = make_paper("中班")
    paper[6]["score"] = automatic
    assert calculate_paper_score(paper)["total_score"] == 4.88
    paper[6]["score"] = apply_speaking_override(CONTEXT, automatic, 5)
    assert calculate_paper_score(paper)["total_score"] == 5
    assert (raw, facts, automatic) == before
