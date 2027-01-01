import json
from copy import deepcopy

import pytest
from test_qa_formal_text_contract import ASR, RESULT, TEXT
from test_trial_2026_paper_scoring import make_paper

from app.evaluation import qa_acoustic_contract
from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import apply_qa_override, score_qa
from app.scoring.registry import PRODUCTION_REGISTRY

CONTEXT = {"task_type": "qa"}
TEXT_MAX = {
    **RESULT,
    "grammar_score": 1,
    "semantic_score": 2,
    "pragmatic_score": 0.5,
    "completeness_score": 0.5,
}
SPEC = {
    "container": "wav",
    "codec": "pcm_s16le",
    "sample_rate": 16000,
    "channels": 1,
    "processing_version": "fixture",
    "ffmpeg_version": "fixture",
    "ffprobe_version": "fixture",
}
ACOUSTIC = {
    **qa_acoustic_contract.CONTRACT,
    "parameters": {**qa_acoustic_contract.PARAMETERS, "audio_spec": SPEC},
}


def inputs(*, active=8, duration=20, rms=-20, gaps=0, text=None):
    return deepcopy(
        [
            {"requirement": ASR, "payload": {"status": "TEXT", "text": "好"}},
            {
                "requirement": TEXT,
                "payload": {
                    "contract": {"source": TEXT["source"], "version": TEXT["version"]},
                    "evaluation": TEXT_MAX if text is None else text,
                },
            },
            {
                "requirement": ACOUSTIC,
                "payload": {
                    "contract": qa_acoustic_contract.CONTRACT,
                    "metrics": {
                        "audio_duration_seconds": duration,
                        "energy_active_duration_seconds": active,
                        "energy_active_ratio": active / duration,
                        "mean_active_frame_rms_dbfs": rms,
                        "internal_long_low_energy_gap_count": gaps,
                    },
                    "audio_evidence": {
                        "recording_id": "recording-id",
                        "original_sha256": "a" * 64,
                        "normalized_sha256": "a" * 64,
                        "processing_id": "b" * 64,
                        "reused_original": True,
                        "audio_spec": SPEC,
                    },
                },
            },
        ]
    )


@pytest.mark.parametrize(
    ("name", "value", "total"),
    [
        ("grammar_score", 0.25, 4.25),
        ("grammar_score", 0.5, 4.5),
        ("grammar_score", 0.75, 4.75),
        ("grammar_score", 1, 5),
        ("semantic_score", 0.5, 3.5),
        ("semantic_score", 1, 4),
        ("semantic_score", 1.5, 4.5),
        ("semantic_score", 2, 5),
        ("pragmatic_score", 0.1, 4.6),
        ("pragmatic_score", 0.3, 4.8),
        ("pragmatic_score", 0.5, 5),
        ("completeness_score", 0, 4.5),
        ("completeness_score", 0.25, 4.75),
        ("completeness_score", 0.5, 5),
    ],
)
def test_all_formal_text_bands(name, value, total):
    result = score_qa(CONTEXT, inputs(text={**TEXT_MAX, name: value}), {})
    assert result["dimensions"][name] == value
    assert result["score"] == total


@pytest.mark.parametrize(
    ("metrics", "band", "review"),
    [
        ({}, 1, False),
        ({"active": 0.349, "duration": 1}, 0.25, True),
        ({"active": 0.35, "duration": 1}, 1, False),
        ({"active": 5}, 1, False),
        ({"active": 4.99}, 0.75, False),
        ({"rms": -42}, 1, False),
        ({"rms": -42.01}, 0.75, False),
        ({"rms": -6}, 1, False),
        ({"rms": -5.99}, 0.75, False),
        ({"gaps": 3}, 1, False),
        ({"gaps": 4}, 0.75, False),
        ({"active": 4.99, "gaps": 4}, 0.5, True),
        ({"active": 4.99, "rms": -5, "gaps": 4}, 0.25, True),
    ],
)
def test_speech_bands_and_registry_recommendations(metrics, band, review):
    evaluations = inputs(**metrics)
    outcome = score_qa(CONTEXT, evaluations, {})
    assert outcome["dimensions"]["speech_clarity_fluency_score"] == band
    assert outcome["score"] == 4 + band
    acoustic = evaluations[2]
    assert (
        PRODUCTION_REGISTRY.review_recommendation(acoustic["requirement"], acoustic["payload"])
        is review
    )


def test_asr_confidence_text_length_and_replay_facts_do_not_change_score():
    evaluations = inputs(active=4.99)
    expected = score_qa(CONTEXT, evaluations, {})
    evaluations[0]["payload"].update(confidence=0.01, text="较长的转写内容。")
    result = score_qa(CONTEXT, evaluations[::-1], {"replay_playback_ids": ["replay"] * 20})
    assert result == expected
    assert result["score"] == 4.75


@pytest.mark.parametrize(
    "payload", [{"status": "NO_TEXT", "text": None}, {"status": "TEXT", "text": " "}, {}]
)
def test_requires_nonblank_asr_text(payload):
    evaluations = inputs()
    evaluations[0]["payload"] = payload
    with pytest.raises(ValueError, match="ASR TEXT"):
        score_qa(CONTEXT, evaluations, {})


@pytest.mark.parametrize(
    "text",
    [
        {"status": "INSUFFICIENT_EVIDENCE", "reasons": ["证据不足"]},
        {**TEXT_MAX, "pragmatic_score": 0.25},
        {**TEXT_MAX, "grammar_score": True},
        {**TEXT_MAX, "semantic_score": float("nan")},
    ],
)
def test_rejects_illegal_text_bands_or_insufficient_evidence(text):
    with pytest.raises(ValueError, match="文本评价"):
        score_qa(CONTEXT, inputs(text=text), {})


def test_rejects_missing_duplicate_or_wrong_evidence_contract():
    asr, text, acoustic = inputs()
    wrong_version = {**acoustic, "requirement": {**ACOUSTIC, "version": "2"}}
    wrong_source = {**asr, "requirement": {"source": "iflytek-ise", "version": "1"}}
    for evaluations in (
        [asr, text],
        [asr, text, text],
        [asr, text, wrong_version],
        [wrong_source, text, acoustic],
        [None, text, acoustic],
    ):
        with pytest.raises(ValueError, match="原始评价"):
            score_qa(CONTEXT, evaluations, {})


@pytest.mark.parametrize(
    "mutation",
    [
        {"metrics": None},
        {"metrics": {"audio_duration_seconds": 1}},
        {"contract": {"source": "local-speaking-acoustic", "version": "1"}},
        {"error_code": "AUDIO_MISSING"},
    ],
)
def test_rejects_invalid_acoustics(mutation):
    evaluations = inputs()
    evaluations[2]["payload"].update(mutation)
    with pytest.raises(ValueError, match="声学评价"):
        score_qa(CONTEXT, evaluations, {})


@pytest.mark.parametrize("value", [0, 5, 4.123456789])
def test_override_preserves_value_and_automatic_score(value):
    automatic = score_qa(CONTEXT, inputs(), {})
    before = deepcopy(automatic)
    assert apply_qa_override(CONTEXT, automatic, value) == {"score": value}
    assert automatic == before


@pytest.mark.parametrize("value", [-1, 5.01, True, "5", float("nan"), float("inf"), None])
def test_rejects_illegal_override(value):
    with pytest.raises(ValueError, match="override_value"):
        apply_qa_override(CONTEXT, {}, value)


def test_deterministic_result_serializes_and_both_scores_feed_paper_rollup():
    evaluations = inputs(active=4.99, text={**TEXT_MAX, "grammar_score": 0.75})
    facts = {"replay_playback_ids": ["replay"]}
    before = deepcopy((evaluations, facts))
    result = score_qa(CONTEXT, evaluations, facts)
    assert result == {
        "score": 4.5,
        "dimensions": {
            "speech_clarity_fluency_score": 0.75,
            "grammar_score": 0.75,
            "semantic_score": 2,
            "pragmatic_score": 0.5,
            "completeness_score": 0.5,
        },
    }
    assert result == score_qa(CONTEXT, evaluations, facts)
    assert (evaluations, facts) == before
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    paper = make_paper()
    paper[6]["score"] = result
    assert calculate_paper_score(paper)["total_score"] == 4.9
    paper[6]["score"] = apply_qa_override(CONTEXT, result, 5)
    assert calculate_paper_score(paper)["total_score"] == 5
