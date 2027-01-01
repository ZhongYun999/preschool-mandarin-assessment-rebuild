"""trial_2026_v1 的单题评分与教师覆盖分。"""

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Context, Decimal, localcontext

from app.evaluation import (
    asr_contract,
    dialogue_acoustic_contract,
    dialogue_text_contract,
    qa_acoustic_contract,
    qa_formal_text_contract,
    speaking_acoustic_contract,
    speaking_qwen_contract,
    speaking_text_contract,
    speaking_text_execution_contract,
)

_CHOICES = ("A", "B", "C")


def _replay_counts(submission_facts: Mapping[str, object]) -> tuple[int, int]:
    replay_ids = submission_facts.get("replay_playback_ids")
    if (
        not isinstance(replay_ids, list)
        or any(not isinstance(identity, str) or not identity.strip() for identity in replay_ids)
        or len(set(replay_ids)) != len(replay_ids)
    ):
        raise ValueError("replay_playback_ids 须为由非空且唯一的字符串组成的列表")
    replay_count = len(replay_ids)
    return replay_count, max(0, replay_count - 1)


def _override_score(override_value: object) -> dict[str, int | float]:
    if (
        isinstance(override_value, bool)
        or not isinstance(override_value, (int, float))
        or not 0 <= override_value <= 5
    ):
        raise ValueError("override_value 须为 0～5 范围内的有限 JSON 数值")
    return {"score": override_value}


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
    replay_count, excess_replay_count = _replay_counts(submission_facts)

    is_correct = selected == reference
    base_score = 5.0 if is_correct else 0.0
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
    return _override_score(override_value)


def _ise_total_score(raw_evaluations: Sequence[Mapping[str, object]]) -> int | float:
    if not isinstance(raw_evaluations, Sequence) or len(raw_evaluations) != 1:
        raise ValueError("跟读题须提供唯一一条 ISE 原始评价")
    evaluation = raw_evaluations[0]
    requirement = evaluation.get("requirement") if isinstance(evaluation, Mapping) else None
    if not isinstance(requirement, Mapping) or (
        requirement.get("source"),
        requirement.get("version"),
    ) != ("iflytek-ise", "1"):
        raise ValueError("跟读题须使用 iflytek-ise/1 原始评价")

    payload = evaluation.get("payload")
    if (
        not isinstance(payload, Mapping)
        or payload.get("is_rejected") is not False
        or payload.get("except_info") != "0"
    ):
        raise ValueError("ISE 原始评价未成功")
    scores = payload.get("scores")
    total = scores.get("total_score") if isinstance(scores, Mapping) else None
    if type(total) not in (int, float) or not 0 <= total <= 100:
        raise ValueError("ISE total_score 须为 0～100 范围内的有限 JSON 数值")
    return total


def score_repetition(
    task_context: Mapping[str, object],
    raw_evaluations: Sequence[Mapping[str, object]],
    submission_facts: Mapping[str, object],
) -> dict[str, int | float]:
    """将 ISE 原始总分折为五分制，再按冻结的主动重听事实扣分。"""
    if task_context.get("task_type") != "repetition":
        raise ValueError("task_type 须为 repetition")
    total = _ise_total_score(raw_evaluations)
    replay_count, excess_replay_count = _replay_counts(submission_facts)
    with localcontext(Context(prec=28)):
        base_score = (Decimal(str(total)) / 20).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        replay_deduction = min(base_score, Decimal("0.50") * excess_replay_count)
        score = base_score - replay_deduction
    return {
        "score": float(score),
        "ise_total_score": total,
        "base_score": float(base_score),
        "replay_count": replay_count,
        "excess_replay_count": excess_replay_count,
        "replay_deduction": float(replay_deduction),
    }


def apply_repetition_override(
    task_context: Mapping[str, object],
    _automatic: Mapping[str, object],
    override_value: object,
) -> dict[str, int | float]:
    """接受教师给出的最终采用分，保留原自动结果。"""
    if task_context.get("task_type") != "repetition":
        raise ValueError("task_type 须为 repetition")
    return _override_score(override_value)


def score_qa(
    task_context: Mapping[str, object],
    raw_evaluations: Sequence[Mapping[str, object]],
    _submission_facts: Mapping[str, object],
) -> dict[str, object]:
    """Fuse formal QA text bands and a locally measured energy-based speech band."""
    if task_context.get("task_type") != "qa":
        raise ValueError("task_type 须为 qa")
    asr = (asr_contract.SOURCE, asr_contract.VERSION)
    text = (qa_formal_text_contract.SOURCE, qa_formal_text_contract.VERSION)
    acoustic = (qa_acoustic_contract.SOURCE, qa_acoustic_contract.VERSION)
    required = (asr, text, acoustic)
    if not isinstance(raw_evaluations, Sequence) or len(raw_evaluations) != len(required):
        raise ValueError("QA 须提供三条必要原始评价")
    payloads = {}
    for evaluation in raw_evaluations:
        requirement = evaluation.get("requirement") if isinstance(evaluation, Mapping) else None
        source = (
            (requirement.get("source"), requirement.get("version"))
            if isinstance(requirement, Mapping)
            else None
        )
        payload = evaluation.get("payload") if isinstance(evaluation, Mapping) else None
        if source not in required or source in payloads or not isinstance(payload, dict):
            raise ValueError("QA 原始评价来源、版本或载荷不合法，或来源重复")
        payloads[source] = payload

    recognition = payloads[asr]
    asr_text = recognition.get("text")
    if recognition.get("status") != "TEXT" or not isinstance(asr_text, str) or not asr_text.strip():
        raise ValueError("QA 评分需要有效 ASR TEXT")
    text_payload = payloads[text]
    bands = text_payload.get("evaluation")
    if text_payload.get("contract") != {"source": text[0], "version": text[1]} or not (
        qa_formal_text_contract.valid_result(bands)
    ):
        raise ValueError("QA 文本评价未成功或档位不合法")
    acoustic_payload = payloads[acoustic]
    if not qa_acoustic_contract.valid_payload(acoustic_payload):
        raise ValueError("QA 声学评价未成功或指标不合法")

    short, count = qa_acoustic_contract.diagnostic_conditions(acoustic_payload["metrics"])
    quarters = 1 if short else 4 - count
    dimensions = {
        "speech_clarity_fluency_score": quarters / 4,
        **{key: bands[key] for key in qa_formal_text_contract.BANDS},
    }
    with localcontext(Context(prec=28)):
        score = sum(Decimal(str(value)) for value in dimensions.values())
    return {"score": float(score), "dimensions": dimensions}


def apply_qa_override(
    task_context: Mapping[str, object],
    _automatic: Mapping[str, object],
    override_value: object,
) -> dict[str, int | float]:
    """Return the teacher's adopted QA score."""
    if task_context.get("task_type") != "qa":
        raise ValueError("task_type 须为 qa")
    return _override_score(override_value)


def _speaking_evidence(raw_evaluations, submission_facts):
    asr_id = (speaking_qwen_contract.SOURCE, speaking_qwen_contract.VERSION)
    acoustic_id = (speaking_acoustic_contract.SOURCE, speaking_acoustic_contract.VERSION_V2)
    text_ids = (
        (speaking_text_execution_contract.QWEN_SOURCE, speaking_text_execution_contract.VERSION),
        (
            speaking_text_execution_contract.DEEPSEEK_SOURCE,
            speaking_text_execution_contract.VERSION,
        ),
    )
    if not isinstance(raw_evaluations, Sequence) or len(raw_evaluations) != 3:
        raise ValueError("Speaking 须提供三类必要原始评价")
    evidence = {}
    for evaluation in raw_evaluations:
        requirement = evaluation.get("requirement") if isinstance(evaluation, Mapping) else None
        identity = (
            (requirement.get("source"), requirement.get("version"))
            if isinstance(requirement, Mapping)
            else None
        )
        if identity not in (asr_id, acoustic_id, *text_ids):
            raise ValueError("Speaking 原始评价来源或版本不符")
        key = "text" if identity in text_ids else identity
        if key in evidence or not isinstance(evaluation.get("payload"), dict):
            raise ValueError("Speaking 原始评价重复或载荷不合法")
        evidence[key] = evaluation

    asr = evidence[asr_id]
    acoustic = evidence[acoustic_id]
    try:
        source = asr["input_refs"]["speaking_source"]
        frozen = submission_facts["segments"]
        if (
            not isinstance(frozen, list)
            or not frozen
            or len(frozen) != len(source["segments"])
            or any(
                facts[key] != value
                for facts, segment in zip(frozen, source["segments"], strict=True)
                for key, value in segment.items()
            )
        ):
            raise ValueError("Speaking 正式 ASR 的片段与冻结作答不一致")
        recognition = speaking_qwen_contract.validate_result(
            asr["payload"],
            asr["requirement"],
            source,
            asr["input_refs"]["dependencies"]["speaking_consumption"],
            asr["provider"],
            asr["model"],
        )
        acoustic_refs = acoustic["input_refs"]
        acoustic_consumption = acoustic_refs["dependencies"]["speaking_consumption"]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("Speaking 正式评价的冻结输入或 ASR 结果不合法") from exc
    if recognition["status"] != "TEXT":
        raise ValueError("Speaking 评分需要正式 ASR 的有效转写")
    if acoustic_refs.get("speaking_source") != source or not (
        speaking_acoustic_contract.valid_v2_payload(
            acoustic["payload"], acoustic["requirement"], source, acoustic_consumption
        )
    ):
        raise ValueError("Speaking 声学评价指标或冻结片段不合法")

    text = evidence["text"]
    requirement = text["requirement"]
    payload = text["payload"]
    bands = payload.get("evaluation")
    if (
        payload.get("business_contract")
        != {"source": speaking_text_contract.SOURCE, "version": speaking_text_contract.VERSION}
        or payload.get("execution_contract")
        != {"source": requirement["source"], "version": requirement["version"]}
        or not speaking_text_execution_contract.supports_source(
            requirement.get("parameters"), requirement["source"]
        )
        or not speaking_text_contract.valid_result(bands)
    ):
        raise ValueError("Speaking 文本评价的合同或档位不合法")
    return bands, acoustic["payload"]["aggregate"]


def _effective_speaking_help(submission_facts):
    count = submission_facts.get("effective_help_count")
    delivered = submission_facts.get("delivered_help")
    if (
        type(count) is not int
        or count < 0
        or not isinstance(delivered, list)
        or count != len(delivered)
    ):
        raise ValueError("Speaking 有效求助计数须与冻结交付记录一致")
    ids = [item.get("help_request_id") if isinstance(item, Mapping) else None for item in delivered]
    if (
        any(not isinstance(identity, str) or not identity.strip() for identity in ids)
        or len(set(ids)) != count
    ):
        raise ValueError("Speaking 冻结交付的求助身份须非空且唯一")
    return count


def score_speaking(
    task_context: Mapping[str, object],
    raw_evaluations: Sequence[Mapping[str, object]],
    submission_facts: Mapping[str, object],
) -> dict[str, object]:
    """Calculate the four Speaking dimensions from frozen evidence."""
    if task_context.get("task_type") != "speaking":
        raise ValueError("task_type 须为 speaking")
    bands, aggregate = _speaking_evidence(raw_evaluations, submission_facts)
    help_count = _effective_speaking_help(submission_facts)
    short, conditions = speaking_acoustic_contract.diagnostic_conditions(aggregate)
    with localcontext(Context(prec=28)):
        quarter = Decimal("0.25")
        speech = quarter * (1 if short else 4 - conditions)
        expression = Decimal(str(bands["expression_naturalness_score"]))
        deduction = min(help_count * quarter, expression - quarter)
        independence = expression - deduction
        score = (
            Decimal(str(bands["content_coherence_score"]))
            + speech
            + Decimal(str(bands["vocabulary_grammar_score"]))
            + independence
        )
    return {
        "score": float(score),
        "dimensions": {
            "content_coherence_score": bands["content_coherence_score"],
            "speech_clarity_fluency_score": float(speech),
            "vocabulary_grammar_score": bands["vocabulary_grammar_score"],
            "expression_naturalness_independence_score": float(independence),
        },
        "support": {
            "effective_help_count": help_count,
            "base_expression_naturalness_score": bands["expression_naturalness_score"],
            "applied_deduction": float(deduction),
        },
    }


def apply_speaking_override(
    task_context: Mapping[str, object],
    _automatic: Mapping[str, object],
    override_value: object,
) -> dict[str, int | float]:
    if task_context.get("task_type") != "speaking":
        raise ValueError("task_type 须为 speaking")
    return _override_score(override_value)


def _dialogue_inputs(task_context, facts, raw_evaluations):
    if not isinstance(raw_evaluations, Sequence) or len(raw_evaluations) != 2:
        raise ValueError("Dialogue 须提供文本和声学评价各一条")
    by_source = {}
    for evaluation in raw_evaluations:
        requirement = evaluation.get("requirement") if isinstance(evaluation, Mapping) else None
        if (
            not isinstance(requirement, dict)
            or requirement.get("version") != "1"
            or requirement.get("source")
            not in (dialogue_text_contract.SOURCE, dialogue_acoustic_contract.SOURCE)
            or requirement["source"] in by_source
        ):
            raise ValueError("Dialogue 评价来源或版本不合法，或来源重复")
        by_source[requirement["source"]] = evaluation

    text = by_source[dialogue_text_contract.SOURCE]
    acoustic = by_source[dialogue_acoustic_contract.SOURCE]
    turns = facts.get("turns")
    target = facts.get("target_rounds")
    if (
        facts.get("schema") != "dialogue-input-v1"
        or type(target) is not int
        or target <= 0
        or target != task_context.get("target_rounds")
        or not isinstance(turns, list)
        or len(turns) != target
    ):
        raise ValueError("Dialogue 冻结轮数不合法")

    try:
        text_refs, acoustic_refs = text["input_refs"], acoustic["input_refs"]
        for field in ("submission_id", "paper_entry_id", "task_revision_id"):
            value = text_refs[field]
            if not isinstance(value, str) or not value.strip() or acoustic_refs[field] != value:
                raise ValueError("Dialogue 两类评价未绑定同一提交")
            if field != "submission_id" and (facts[field] != value or task_context[field] != value):
                raise ValueError("Dialogue 评价与冻结题目不一致")
        text_input, acoustic_input = text_refs["dependencies"], acoustic_refs["dependencies"]
        identities = text_input["turns"]
        if (
            not isinstance(text_input["attempt_id"], str)
            or not text_input["attempt_id"].strip()
            or text_input["attempt_id"] != acoustic_input["attempt_id"]
            or not isinstance(identities, list)
            or len(identities) != target
            or identities != acoustic_input["turns"]
        ):
            raise ValueError("Dialogue 评价未覆盖同一组冻结轮次")
        for position, (turn, identity) in enumerate(zip(turns, identities, strict=True), 1):
            if (
                type(turn["position"]) is not int
                or turn["position"] != position
                or type(identity["position"]) is not int
                or identity["position"] != position
                or any(
                    identity[field] != turn[field]
                    for field in ("turn_id", "recording_id", "sha256", "media_type")
                )
                or identity["asr_evidence_id"] != turn["asr"]["evidence_id"]
            ):
                raise ValueError("Dialogue 冻结录音或 ASR 身份不一致")
        for field in ("turn_id", "recording_id", "asr_evidence_id"):
            values = [identity[field] for identity in identities]
            if (
                any(not isinstance(value, str) or not value.strip() for value in values)
                or len(set(values)) != target
            ):
                raise ValueError("Dialogue 冻结轮次、录音及 ASR 身份须唯一")
        text_payload = text["payload"]
        bands = text_payload["evaluation"]
        text_params = text["requirement"]["parameters"]
        if (
            not dialogue_text_contract.valid_parameters(text_params)
            or text_payload["contract"] != {"source": dialogue_text_contract.SOURCE, "version": "1"}
            or any(text_payload.get(key) != value for key, value in text_params.items())
            or not dialogue_text_contract.valid_result(bands)
            or not any(turn["asr"]["semantic"] == "TRANSCRIBED" for turn in turns)
        ):
            raise ValueError("Dialogue 文本评价不合法或没有可用转写")
        if not dialogue_acoustic_contract.valid_payload(
            acoustic["payload"], acoustic["requirement"]["parameters"], identities
        ):
            raise ValueError("Dialogue 声学评价或录音身份不合法")
        return bands, acoustic["payload"]["turns"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Dialogue 评价或冻结事实缺失") from exc


def _dialogue_replay_details(facts):
    turns = facts["turns"]
    initial_ids = [turn.get("initial_playback_id") for turn in turns]
    guide = facts.get("guide_playback_id")
    if guide is not None:
        initial_ids.append(guide)
    if any(not isinstance(value, str) or not value.strip() for value in initial_ids):
        raise ValueError("Dialogue 首播或 GUIDE 身份不合法")
    seen = set(initial_ids)
    details = []
    for turn in turns:
        count, excess = _replay_counts(turn)
        if type(turn.get("replay_count")) is not int or count != turn["replay_count"]:
            raise ValueError("Dialogue 每轮重听计数须与冻结列表一致")
        ids = turn["replay_playback_ids"]
        if not seen.isdisjoint(ids):
            raise ValueError("Dialogue 重听身份与其他轮次、首播或 GUIDE 重复")
        seen.update(ids)
        details.append(
            {
                "position": turn["position"],
                "replay_count": count,
                "excess_replay_count": excess,
            }
        )
    total = facts.get("replay_count")
    if type(total) is not int or total != sum(turn["replay_count"] for turn in details):
        raise ValueError("Dialogue 总重听计数须与各轮冻结计数一致")
    return details


def score_dialogue(
    task_context: Mapping[str, object],
    raw_evaluations: Sequence[Mapping[str, object]],
    submission_facts: Mapping[str, object],
) -> dict[str, object]:
    """Use full-turn text and acoustic evidence, then apply per-turn replay deductions."""
    if task_context.get("task_type") != "dialogue":
        raise ValueError("task_type 须为 dialogue")
    bands, acoustic_turns = _dialogue_inputs(task_context, submission_facts, raw_evaluations)
    replay_details = _dialogue_replay_details(submission_facts)
    total_excess = sum(turn["excess_replay_count"] for turn in replay_details)
    weighted_quarters = weight_total = 0
    for turn in acoustic_turns:
        short, count = qa_acoustic_contract.diagnostic_conditions(turn["metrics"])
        weight = max(turn["stats"]["active_samples"], 4000)
        weighted_quarters += (1 if short else 4 - count) * weight
        weight_total += weight
    # Round the weighted quarter count to the nearest integer, with ties upward.
    quarters = (2 * weighted_quarters + weight_total) // (2 * weight_total)
    with localcontext(Context(prec=28)):
        speech = Decimal("0.25") * quarters
        dimensions = {key: bands[key] for key in dialogue_text_contract.BANDS}
        base = speech + sum(Decimal(str(value)) for value in dimensions.values())
        applied = min(base, Decimal("0.5") * total_excess)
        score = base - applied
    return {
        "score": float(score),
        "base_score": float(base),
        "dimensions": {**dimensions, "speech_clarity_fluency_score": float(speech)},
        "replay_deduction": {
            "turns": replay_details,
            "total_excess_replay_count": total_excess,
            "applied_deduction": float(applied),
        },
    }


def apply_dialogue_override(
    task_context: Mapping[str, object],
    _automatic: Mapping[str, object],
    override_value: object,
) -> dict[str, int | float]:
    if task_context.get("task_type") != "dialogue":
        raise ValueError("task_type 须为 dialogue")
    return _override_score(override_value)
