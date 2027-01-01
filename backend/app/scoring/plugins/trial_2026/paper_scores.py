"""trial_2026_v1 的纯整卷评分算法。"""

from collections import Counter
from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext
from operator import itemgetter
from typing import Any

_GRADE_WEIGHTS = {
    "小班": {
        "instruction": Decimal("0.30"),
        "repetition": Decimal("0.30"),
        "qa": Decimal("0.20"),
        "dialogue": Decimal("0.20"),
    },
    "中班": {
        "instruction": Decimal("0.20"),
        "repetition": Decimal("0.30"),
        "dialogue": Decimal("0.25"),
        "speaking": Decimal("0.25"),
    },
    "大班": {
        "instruction": Decimal("0.20"),
        "repetition": Decimal("0.20"),
        "dialogue": Decimal("0.30"),
        "speaking": Decimal("0.30"),
    },
}
_TASK_COUNTS = {"instruction": 5, "repetition": 3, "qa": 1, "dialogue": 1, "speaking": 1}
_REPETITION_WEIGHTS = (Decimal("0.30"), Decimal("0.30"), Decimal("0.40"))


class TrialPaperScoreError(ValueError):
    """冻结试卷结构或单题采用分不满足试测评分合同。"""


def validate_paper_structure(entries: Sequence[Mapping[str, Any]]) -> str:
    """验证冻结条目的结构并返回全卷学段，预检时可省略分数。"""
    if len(entries) != 10:
        raise TrialPaperScoreError("trial_2026 试卷须包含十个条目")
    entry_ids: set[str] = set()
    positions: set[int] = set()
    counts: Counter[str] = Counter()
    grades: set[str] = set()
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise TrialPaperScoreError("试卷条目须为对象")
        entry_id = entry.get("paper_entry_id")
        position = entry.get("position")
        grade = entry.get("grade_level")
        task_type = entry.get("task_type")
        if not isinstance(entry_id, str) or not entry_id.strip() or entry_id in entry_ids:
            raise TrialPaperScoreError("paper_entry_id 须为非空且唯一的字符串")
        if type(position) is not int or position in positions:
            raise TrialPaperScoreError("position 须为唯一的整数")
        if not isinstance(grade, str) or grade not in _GRADE_WEIGHTS:
            raise TrialPaperScoreError("trial_2026 仅支持小班、中班、大班学段")
        if not isinstance(task_type, str) or task_type not in _TASK_COUNTS:
            raise TrialPaperScoreError("trial_2026 试卷包含不支持的题型")
        entry_ids.add(entry_id)
        positions.add(position)
        grades.add(grade)
        counts[task_type] += 1

    if len(grades) != 1:
        raise TrialPaperScoreError("trial_2026 试卷的所有题目须属于同一学段")
    grade = next(iter(grades))
    if counts != {task_type: _TASK_COUNTS[task_type] for task_type in _GRADE_WEIGHTS[grade]}:
        raise TrialPaperScoreError(f"{grade}试卷题型数量与 trial_2026 矩阵不符")
    return grade


def _adopted_score(entry: Mapping[str, Any]) -> Decimal:
    result = entry.get("score")
    value = result.get("score") if isinstance(result, Mapping) else None
    message = f"题序 {entry['position']} 的 score.score 须为 0～5 范围内的有限数值"
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TrialPaperScoreError(message)
    score = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    if not score.is_finite() or not 0 <= score <= 5:
        raise TrialPaperScoreError(message)
    return score or Decimal(0)


def _level(total: Decimal) -> str:
    if total >= Decimal("4.50"):
        return "优秀"
    if total >= Decimal("4.00"):
        return "良好"
    if total >= Decimal("3.00"):
        return "合格"
    return "不合格"


def calculate_paper_score(task_scores: Sequence[Mapping[str, Any]]) -> dict:
    """使用每题已确定的采用分计算可保存为 JSON 的整卷结果。"""
    grade = validate_paper_structure(task_scores)
    groups: dict[str, list[Decimal]] = {task_type: [] for task_type in _GRADE_WEIGHTS[grade]}
    for entry in sorted(task_scores, key=itemgetter("position")):
        groups[entry["task_type"]].append(_adopted_score(entry))

    # 两层权重最多增加四位小数，另为整数部分保留一位有效数字。
    lowest_exponent = min(
        score.as_tuple().exponent for scores in groups.values() for score in scores
    )
    with localcontext(Context(prec=max(28, 5 - lowest_exponent))):
        total = Decimal(0)
        summaries = []
        for task_type, weight in _GRADE_WEIGHTS[grade].items():
            scores = groups[task_type]
            if task_type == "instruction":
                score = sum(scores) / len(scores)
            elif task_type == "repetition":
                score = sum(
                    value * factor
                    for value, factor in zip(scores, _REPETITION_WEIGHTS, strict=True)
                )
            else:
                score = scores[0]
            contribution = score * weight
            total += contribution
            summaries.append((task_type, score, weight, contribution))

        total = total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        percent = total * 20
        level = _level(total)

    return {
        "total_score": float(total),
        "total_score_percent": float(percent),
        "level": level,
        "task_type_summaries": [
            {
                "task_type": task_type,
                "score": float(score),
                "weight": float(weight),
                "weighted_score": float(contribution),
            }
            for task_type, score, weight, contribution in summaries
        ],
    }
