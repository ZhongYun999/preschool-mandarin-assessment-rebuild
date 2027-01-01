"""trial_2026_v1 的单题评分与教师覆盖分。"""

from collections.abc import Mapping

_CHOICES = ("A", "B", "C")


def score_instruction(
    task_context: Mapping[str, object],
    _raw_evaluations: object,
    submission_facts: Mapping[str, object],
) -> dict[str, object]:
    """根据冻结选项和已确认的主动重听事实计算自动分。"""
    if task_context.get("task_type") != "instruction":
        raise ValueError("task_type 须为 instruction")
    reference = task_context.get("reference_answer")
    if reference not in _CHOICES:
        raise ValueError("reference_answer 须为 A、B 或 C")
    selected = submission_facts.get("selected_choice_id")
    if selected not in _CHOICES:
        raise ValueError("selected_choice_id 须为 A、B 或 C")
    replay_ids = submission_facts.get("replay_playback_ids")
    if (
        not isinstance(replay_ids, list)
        or any(not isinstance(identity, str) or not identity.strip() for identity in replay_ids)
        or len(set(replay_ids)) != len(replay_ids)
    ):
        raise ValueError("replay_playback_ids 须为由非空且唯一的字符串组成的列表")

    is_correct = selected == reference
    base_score = 5.0 if is_correct else 0.0
    replay_count = len(replay_ids)
    excess_replay_count = max(0, replay_count - 1)
    replay_deduction = min(base_score, 0.25 * excess_replay_count)
    return {
        "score": base_score - replay_deduction,
        "base_score": base_score,
        "is_correct": is_correct,
        "replay_count": replay_count,
        "excess_replay_count": excess_replay_count,
        "replay_deduction": replay_deduction,
    }


def apply_instruction_override(
    task_context: Mapping[str, object],
    _automatic: Mapping[str, object],
    override_value: object,
) -> dict[str, int | float]:
    """接受教师给出的最终采用分，保留原自动结果。"""
    if task_context.get("task_type") != "instruction":
        raise ValueError("task_type 须为 instruction")
    if (
        isinstance(override_value, bool)
        or not isinstance(override_value, (int, float))
        or not 0 <= override_value <= 5
    ):
        raise ValueError("override_value 须为 0～5 范围内的有限 JSON 数值")
    return {"score": override_value}
