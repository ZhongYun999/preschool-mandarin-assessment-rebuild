import json
from copy import deepcopy
from decimal import localcontext
from pathlib import Path

import pytest
from test_trial_2026_paper_scoring import make_paper

from app.evaluation.iflytek_ise import parse_xml, valid_parameters
from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import apply_repetition_override, score_repetition

TASK_CONTEXT = {"task_type": "repetition"}


def ise_evaluation(total=80):
    return {
        "evaluation_id": "evaluation-1",
        "payload": {
            "scores": {"total_score": total, "accuracy_score": 100},
            "is_rejected": False,
            "except_info": "0",
        },
        "input_refs": {},
        "requirement": {
            "source": "iflytek-ise",
            "version": "1",
            "parameters": {
                "category": "read_sentence",
                "group": "pupil",
                "grade": "junior",
                "audio_spec": {
                    "container": "wav",
                    "codec": "pcm_s16le",
                    "sample_rate": 16000,
                    "channels": 1,
                    "processing_version": "ise-fixture",
                    "ffmpeg_version": "fixture",
                    "ffprobe_version": "fixture",
                },
            },
        },
        "provider": "iflytek",
        "model": "iflytek-ise-streaming",
        "engine_version": "1",
    }


def submission(replays=0):
    return {"replay_playback_ids": [f"replay-{index}" for index in range(replays)]}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (100, 5.0),
        (80, 4.0),
        (92.5112, 4.63),
        (92.49999, 4.62),
        (92.5, 4.63),
        (0.09999999999999999, 0.0),
        (0.1, 0.01),
        (0, 0.0),
    ],
)
def test_converts_original_score_with_decimal_half_up(raw, expected):
    with localcontext() as context:
        context.prec = 2
        result = score_repetition(TASK_CONTEXT, [ise_evaluation(raw)], submission())
    assert result["ise_total_score"] == raw
    assert result["base_score"] == result["score"] == expected


@pytest.mark.parametrize(
    ("replays", "excess", "deduction", "score"),
    [(0, 0, 0, 4), (1, 0, 0, 4), (2, 1, 0.5, 3.5), (3, 2, 1, 3), (1000, 999, 4, 0)],
)
def test_deducts_only_excess_replays_and_stops_at_zero(replays, excess, deduction, score):
    assert score_repetition(TASK_CONTEXT, [ise_evaluation()], submission(replays)) == {
        "score": score,
        "ise_total_score": 80,
        "base_score": 4,
        "replay_count": replays,
        "excess_replay_count": excess,
        "replay_deduction": deduction,
    }


@pytest.mark.parametrize(("raw", "deduction"), [(0, 0), (3, 0.15)])
def test_actual_deduction_can_be_less_than_half_a_point(raw, deduction):
    result = score_repetition(TASK_CONTEXT, [ise_evaluation(raw)], submission(2))
    assert result["score"] == 0
    assert result["replay_deduction"] == deduction


@pytest.mark.parametrize(
    "invalid", [None, float("nan"), float("inf"), -float("inf"), True, False, "80", -0.01, 100.01]
)
def test_rejects_invalid_total_score(invalid):
    with pytest.raises(ValueError, match="total_score"):
        score_repetition(TASK_CONTEXT, [ise_evaluation(invalid)], submission())


@pytest.mark.parametrize("scores", [None, {}, [], {"accuracy_score": 80}])
def test_does_not_substitute_missing_total_score(scores):
    evaluation = ise_evaluation()
    evaluation["payload"]["scores"] = scores
    with pytest.raises(ValueError, match="total_score"):
        score_repetition(TASK_CONTEXT, [evaluation], submission())


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("is_rejected", True),
        ("is_rejected", None),
        ("is_rejected", 0),
        ("except_info", "28673"),
        ("except_info", None),
        ("except_info", 0),
    ],
)
def test_rejects_unsuccessful_evaluation_even_with_score(field, invalid):
    evaluation = ise_evaluation()
    evaluation["payload"][field] = invalid
    with pytest.raises(ValueError, match="未成功"):
        score_repetition(TASK_CONTEXT, [evaluation], submission())


@pytest.mark.parametrize(
    "evaluations",
    [None, [], [ise_evaluation(), ise_evaluation()], [ise_evaluation(), {"requirement": {}}]],
)
def test_requires_exactly_one_evaluation(evaluations):
    with pytest.raises(ValueError, match="唯一一条"):
        score_repetition(TASK_CONTEXT, evaluations, submission())


@pytest.mark.parametrize(
    "requirement",
    [None, {}, {"source": "llm", "version": "1"}, {"source": "iflytek-ise", "version": "2"}],
)
def test_rejects_wrong_or_missing_source_and_version(requirement):
    evaluation = ise_evaluation()
    evaluation["requirement"] = requirement
    with pytest.raises(ValueError, match="iflytek-ise/1"):
        score_repetition(TASK_CONTEXT, [evaluation], submission())


@pytest.mark.parametrize(
    "facts",
    [
        {"replay_count": 0},
        {"replay_playback_ids": "replay"},
        {"replay_playback_ids": [""]},
        {"replay_playback_ids": [1]},
        {"replay_playback_ids": ["same", "same"]},
    ],
)
def test_rejects_missing_malformed_and_duplicate_replay_ids(facts):
    with pytest.raises(ValueError, match="replay_playback_ids"):
        score_repetition(TASK_CONTEXT, [ise_evaluation()], facts)


@pytest.mark.parametrize("value", [0, 5, 4.123456789])
def test_override_returns_exact_value_and_keeps_automatic_result(value):
    automatic = score_repetition(TASK_CONTEXT, [ise_evaluation()], submission(3))
    original = automatic.copy()
    result = apply_repetition_override(TASK_CONTEXT, automatic, value)
    assert result == {"score": value}
    assert type(result["score"]) is type(value)
    assert automatic == original


@pytest.mark.parametrize(
    "invalid", [True, False, None, "4", -0.01, 5.01, float("nan"), float("inf"), -float("inf")]
)
def test_rejects_invalid_override(invalid):
    automatic = score_repetition(TASK_CONTEXT, [ise_evaluation()], submission(3))
    with pytest.raises(ValueError, match="override_value"):
        apply_repetition_override(TASK_CONTEXT, automatic, invalid)


def test_existing_read_sentence_payload_is_consumed_without_mutation_and_serializes():
    sample = Path(__file__).parent / "fixtures" / "iflytek_ise_read_sentence.xml"
    evaluation = ise_evaluation()
    assert valid_parameters(evaluation["requirement"]["parameters"])
    evaluation["payload"] = parse_xml(sample.read_text(encoding="utf-8"))
    facts = submission(2)
    original = deepcopy((evaluation, facts))
    result = score_repetition(TASK_CONTEXT, [evaluation], facts)
    assert result == {
        "score": 4.13,
        "ise_total_score": 92.5112,
        "base_score": 4.63,
        "replay_count": 2,
        "excess_replay_count": 1,
        "replay_deduction": 0.5,
    }
    assert score_repetition(TASK_CONTEXT, [evaluation], facts) == result
    assert (evaluation, facts) == original
    assert json.loads(json.dumps(result, allow_nan=False)) == result


def test_auto_and_override_results_feed_weighted_paper_rollup():
    paper = make_paper()
    for index, raw, replays in ((1, 100, 0), (4, 80, 2), (8, 80, 3)):
        paper[index]["score"] = score_repetition(
            TASK_CONTEXT, [ise_evaluation(raw)], submission(replays)
        )
    initial = calculate_paper_score(paper)
    assert initial["total_score"] == 4.63
    repetition = next(
        row for row in initial["task_type_summaries"] if row["task_type"] == "repetition"
    )
    assert repetition["score"] == 3.75  # 5 × 30% + 3.5 × 30% + 3 × 40%

    automatic = paper[8]["score"]
    paper[8]["score"] = apply_repetition_override(TASK_CONTEXT, automatic, 4)
    reviewed = calculate_paper_score(paper)
    assert reviewed["total_score"] == 4.75
    repetition = next(
        row for row in reviewed["task_type_summaries"] if row["task_type"] == "repetition"
    )
    assert repetition["score"] == 4.15
    assert automatic["score"] == 3.0
