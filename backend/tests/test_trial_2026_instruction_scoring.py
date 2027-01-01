import json
from copy import deepcopy

import pytest
from test_trial_2026_paper_scoring import make_paper

from app.scoring.plugins.trial_2026.paper_scores import calculate_paper_score
from app.scoring.plugins.trial_2026.task_scores import (
    apply_instruction_override,
    score_instruction,
)

TASK_CONTEXT = {"task_type": "instruction", "reference_answer": "A"}


def submission(choice="A", replays=0):
    return {
        "selected_choice_id": choice,
        "replay_playback_ids": [f"replay-{index}" for index in range(replays)],
    }


@pytest.mark.parametrize("reference", ("A", "B", "C"))
@pytest.mark.parametrize("selected", ("A", "B", "C"))
def test_choice_correctness(reference, selected):
    context = {**TASK_CONTEXT, "reference_answer": reference}
    result = score_instruction(context, [], submission(selected))
    expected = 5.0 if selected == reference else 0.0
    assert result["is_correct"] is (selected == reference)
    assert result["base_score"] == expected
    assert result["score"] == expected


@pytest.mark.parametrize(
    ("replays", "excess", "deduction", "score"),
    [
        (0, 0, 0.0, 5.0),
        (1, 0, 0.0, 5.0),
        (2, 1, 0.25, 4.75),
        (3, 2, 0.5, 4.50),
        (20, 19, 4.75, 0.25),
        (21, 20, 5.0, 0.0),
        (1000, 999, 5.0, 0.0),
    ],
)
def test_replay_deduction(replays, excess, deduction, score):
    assert score_instruction(TASK_CONTEXT, [], submission(replays=replays)) == {
        "score": score,
        "base_score": 5.0,
        "is_correct": True,
        "replay_count": replays,
        "excess_replay_count": excess,
        "replay_deduction": deduction,
    }


@pytest.mark.parametrize("replays", [0, 2, 1000])
def test_wrong_answer_stays_zero_after_replays(replays):
    result = score_instruction(TASK_CONTEXT, [], submission("B", replays))
    assert result["replay_count"] == replays
    assert result["base_score"] == result["replay_deduction"] == result["score"] == 0.0


@pytest.mark.parametrize(
    ("context", "facts", "field"),
    [
        ({"reference_answer": "A"}, submission(), "task_type"),
        ({**TASK_CONTEXT, "task_type": "qa"}, submission(), "task_type"),
        ({"task_type": "instruction"}, submission(), "reference_answer"),
        ({**TASK_CONTEXT, "reference_answer": "a"}, submission(), "reference_answer"),
        ({**TASK_CONTEXT, "reference_answer": " A "}, submission(), "reference_answer"),
        ({**TASK_CONTEXT, "reference_answer": ["A"]}, submission(), "reference_answer"),
        (TASK_CONTEXT, {"replay_playback_ids": []}, "selected_choice_id"),
        (TASK_CONTEXT, submission("D"), "selected_choice_id"),
        (TASK_CONTEXT, submission(True), "selected_choice_id"),
        (TASK_CONTEXT, {"selected_choice_id": "A", "replay_count": 0}, "replay_playback_ids"),
    ],
)
def test_missing_or_invalid_facts_are_rejected(context, facts, field):
    with pytest.raises(ValueError, match=field):
        score_instruction(context, [], facts)


@pytest.mark.parametrize(
    "invalid_ids",
    [None, 2, "replay-a", ("replay-a",), ["replay-a", 1], [""], ["   "], ["same", "same"]],
)
def test_malformed_or_duplicate_replay_ids_are_rejected(invalid_ids):
    facts = {**submission(), "replay_playback_ids": invalid_ids}
    with pytest.raises(ValueError, match="replay_playback_ids"):
        score_instruction(TASK_CONTEXT, [], facts)


def test_raw_evaluations_and_extra_inputs_are_ignored():
    facts = {**submission(replays=2), "replay_count": 100, "is_correct": False}
    expected = score_instruction(TASK_CONTEXT, [], facts)
    unexpected_evaluations = [{"payload": {"score": 0, "is_correct": False}}]
    assert expected["score"] == 4.75
    assert score_instruction(TASK_CONTEXT, unexpected_evaluations, facts) == expected


@pytest.mark.parametrize("override", [0, 5.0, 4.123456789123456])
def test_teacher_override_uses_value_directly(override):
    automatic = score_instruction(TASK_CONTEXT, [], submission(replays=2))
    result = apply_instruction_override(TASK_CONTEXT, automatic, override)
    assert result == {"score": override}
    assert type(result["score"]) is type(override)
    assert json.loads(json.dumps(result, allow_nan=False)) == result


@pytest.mark.parametrize(
    "invalid_override",
    [True, False, None, "4.0", {}, float("nan"), float("inf"), -float("inf"), -0.01, 5.01],
)
def test_teacher_override_rejects_invalid_value(invalid_override):
    automatic = score_instruction(TASK_CONTEXT, [], submission())
    with pytest.raises(ValueError, match="override_value"):
        apply_instruction_override(TASK_CONTEXT, automatic, invalid_override)


def test_automatic_result_and_override_feed_same_paper_algorithm_without_mutation():
    context = {**TASK_CONTEXT, "prompt_text": "仅用于测试的题干"}
    facts = submission(replays=2)
    inputs_before = deepcopy((context, facts))
    automatic = score_instruction(context, [], facts)
    automatic_before = deepcopy(automatic)
    override = apply_instruction_override(context, automatic, 5.0)

    paper = make_paper()
    paper[0]["score"] = json.loads(json.dumps(automatic, allow_nan=False))
    assert paper[0]["score"] == automatic_before
    assert calculate_paper_score(paper)["total_score"] == 4.99
    paper[0]["score"] = override
    assert calculate_paper_score(paper)["total_score"] == 5.0
    assert override == {"score": 5.0}
    assert automatic == automatic_before
    assert (context, facts) == inputs_before
