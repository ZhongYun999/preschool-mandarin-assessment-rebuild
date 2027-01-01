import json
from copy import deepcopy
from decimal import Decimal, localcontext

import pytest

from app.scoring.plugins.trial_2026.paper_scores import (
    TrialPaperScoreError,
    calculate_paper_score,
    validate_paper_structure,
)

GRADES = ("小班", "中班", "大班")


def make_paper(grade="小班", scores=(5,) * 10):
    task_types = (
        "instruction",
        "repetition",
        "instruction",
        "dialogue",
        "repetition",
        "instruction",
        "qa" if grade == "小班" else "speaking",
        "instruction",
        "repetition",
        "instruction",
    )
    return [
        {
            "paper_entry_id": f"entry-{100 - position}",
            "position": position,
            "task_type": task_type,
            "grade_level": grade,
            "score": {"score": score},
        }
        for position, (task_type, score) in enumerate(zip(task_types, scores, strict=True), 1)
    ]


def by_type(result):
    return {row["task_type"]: row for row in result["task_type_summaries"]}


@pytest.mark.parametrize(
    ("grade", "other_type", "weights", "contributions", "total", "percent", "level"),
    [
        ("小班", "qa", (0.30, 0.30, 0.20, 0.20), (0.60, 1.05, 0.60, 1.00), 3.25, 65.0, "合格"),
        (
            "中班",
            "speaking",
            (0.20, 0.30, 0.25, 0.25),
            (0.40, 1.05, 0.75, 1.25),
            3.45,
            69.0,
            "合格",
        ),
        (
            "大班",
            "speaking",
            (0.20, 0.20, 0.30, 0.30),
            (0.40, 0.70, 0.90, 1.50),
            3.50,
            70.0,
            "合格",
        ),
    ],
)
def test_grade_weights_and_full_paper(
    grade, other_type, weights, contributions, total, percent, level
):
    paper = make_paper(grade, (0, 0, 1, 3, 5, 2, 5, 3, 5, 4))
    result = calculate_paper_score(paper)
    summaries = by_type(result)
    expected = {
        task_type: {
            "task_type": task_type,
            "score": score,
            "weight": weight,
            "weighted_score": contribution,
        }
        for task_type, score, weight, contribution in zip(
            ("instruction", "repetition", "dialogue", other_type),
            (2.0, 3.5, 3.0, 5.0),
            weights,
            contributions,
            strict=True,
        )
    }
    assert len(result["task_type_summaries"]) == 4
    assert summaries == expected
    assert (result["total_score"], result["total_score_percent"], result["level"]) == (
        total,
        percent,
        level,
    )


@pytest.mark.parametrize("grade", GRADES)
@pytest.mark.parametrize(("score", "level"), [(0, "不合格"), (5, "优秀")])
def test_all_zero_or_all_full(grade, score, level):
    result = calculate_paper_score(make_paper(grade, (score,) * 10))
    assert result["total_score"] == score
    assert result["total_score_percent"] == score * 20
    assert result["level"] == level
    assert all(row["score"] == score for row in result["task_type_summaries"])


@pytest.mark.parametrize("grade", GRADES)
@pytest.mark.parametrize(("scores", "expected"), [((5, 5, 0), 3.0), ((0, 5, 5), 3.5)])
def test_repetition_uses_relative_frozen_order(grade, scores, expected):
    paper = make_paper(grade)
    for index, score in zip((1, 4, 8), scores, strict=True):
        paper[index]["score"]["score"] = score
    for entry in paper:
        entry["position"] *= 10
    shuffled = paper[6:] + paper[:6][::-1]
    result = calculate_paper_score(paper)
    assert by_type(result)["repetition"]["score"] == expected
    assert calculate_paper_score(shuffled) == result


def test_keeps_intermediate_scores_and_contributions_unrounded():
    result = calculate_paper_score(make_paper(scores=(0.01, 0.01, 0, 0, 0, 0, 0.02, 0, 0, 0)))
    summaries = by_type(result)
    assert summaries["instruction"]["score"] == 0.002
    assert summaries["instruction"]["weighted_score"] == 0.0006
    assert summaries["repetition"]["score"] == 0.003
    assert summaries["repetition"]["weighted_score"] == 0.0009
    assert result["total_score"] == 0.01
    assert result["total_score_percent"] == 0.2


@pytest.mark.parametrize(
    ("raw", "total", "percent", "level"),
    [
        (2.994, 2.99, 59.8, "不合格"),
        (2.995, 3.00, 60.0, "合格"),
        (3.994, 3.99, 79.8, "合格"),
        (3.995, 4.00, 80.0, "良好"),
        (4.494, 4.49, 89.8, "良好"),
        (4.495, 4.50, 90.0, "优秀"),
        (Decimal("4.49499999999999999999999999999999999999"), 4.49, 89.8, "良好"),
    ],
)
def test_final_half_up_controls_level_and_percent(raw, total, percent, level):
    with localcontext() as context:
        context.prec = 2
        result = calculate_paper_score(make_paper(scores=(raw,) * 10))
    assert result["total_score"] == total
    assert result["total_score_percent"] == percent
    assert result["level"] == level


@pytest.mark.parametrize("grade", GRADES)
def test_structure_validation_can_run_before_scores_exist(grade):
    paper = make_paper(grade)
    for entry in paper:
        del entry["score"]
    assert validate_paper_structure(paper) == grade
    with pytest.raises(TrialPaperScoreError, match="score.score"):
        calculate_paper_score(paper)


@pytest.mark.parametrize(
    ("grade", "replacement"),
    [("小班", "speaking"), ("中班", "qa"), ("大班", "qa")],
)
def test_rejects_wrong_matrix_even_with_ten_entries(grade, replacement):
    paper = make_paper(grade)
    paper[6]["task_type"] = replacement
    with pytest.raises(TrialPaperScoreError, match="矩阵"):
        calculate_paper_score(paper)


def test_rejects_missing_required_entry():
    with pytest.raises(TrialPaperScoreError, match="十个条目"):
        calculate_paper_score(make_paper()[:-1])


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("paper_entry_id", "", "paper_entry_id"),
        ("paper_entry_id", "entry-98", "paper_entry_id"),
        ("position", 2, "position"),
        ("position", True, "position"),
        ("position", 1.0, "position"),
        ("grade_level", "中班", "同一学段"),
        ("grade_level", "托班", "学段"),
        ("grade_level", "small", "学段"),
        ("task_type", "mandarin_norm", "题型"),
        ("score", {}, "score.score"),
        ("score", 5, "score.score"),
    ],
)
def test_rejects_damaged_entry(key, value, message):
    paper = make_paper()
    paper[0][key] = value
    with pytest.raises(TrialPaperScoreError, match=message):
        calculate_paper_score(paper)


@pytest.mark.parametrize(
    "invalid",
    [
        -0.01,
        5.01,
        float("nan"),
        float("inf"),
        float("-inf"),
        Decimal("sNaN"),
        True,
        False,
        None,
        "4.00",
        [],
    ],
)
def test_rejects_invalid_adopted_score(invalid):
    paper = make_paper()
    paper[0]["score"]["score"] = invalid
    with pytest.raises(TrialPaperScoreError, match=r"题序 1 的 score\.score"):
        calculate_paper_score(paper)


def test_teacher_override_uses_same_algorithm():
    automatic = make_paper(scores=(3,) * 10)
    effective = deepcopy(automatic)
    effective[8]["score"]["score"] = 5

    before = calculate_paper_score(automatic)
    after = calculate_paper_score(effective)
    assert before["total_score"] == 3.0
    assert after["total_score"] == 3.24
    assert by_type(after)["repetition"]["score"] == 3.8


def test_calculation_is_deterministic_preserves_input_and_serializes_as_json():
    paper = make_paper("大班", (Decimal("3.25"), 0, 2, 3, 3.75, 2, 1, 2, 5, 4))[::-1]
    original = deepcopy(paper)
    result = calculate_paper_score(paper)

    assert calculate_paper_score(paper) == result
    assert paper == original
    assert json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False)) == result
