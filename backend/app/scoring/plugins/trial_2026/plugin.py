"""正式试测评分插件及其逐题冻结需求。"""

import os
from dataclasses import asdict

from app.evaluation import (
    asr_contract,
    dialogue_acoustic_contract,
    qa_acoustic_contract,
    speaking_acoustic_contract,
    speaking_qwen_contract,
)
from app.evaluation import speaking_text_execution_contract as speaking_text
from app.media.audio_inspection import AudioError, AudioTools
from app.media.audio_normalization import AudioSpec
from app.scoring.plugins.trial_2026.paper_scores import (
    calculate_paper_score,
    validate_paper_structure,
)

_ISE = ("iflytek-ise", "1")
_QA_TEXT = ("qa-text-evaluation", "1")
_DIALOGUE_TEXT = ("dialogue-text-evaluation", "1")
_SOURCES = {
    "instruction": (),
    "repetition": (_ISE,),
    "qa": (
        (asr_contract.SOURCE, asr_contract.VERSION),
        _QA_TEXT,
        (qa_acoustic_contract.SOURCE, qa_acoustic_contract.VERSION),
    ),
    "speaking": (
        (speaking_qwen_contract.SOURCE, speaking_qwen_contract.VERSION),
        None,  # One supported text provider is selected at publication.
        (speaking_acoustic_contract.SOURCE, speaking_acoustic_contract.VERSION_V2),
    ),
    "dialogue": (
        _DIALOGUE_TEXT,
        (dialogue_acoustic_contract.SOURCE, dialogue_acoustic_contract.VERSION),
    ),
}


def _requirement(identity, parameters):
    source, version = identity
    return {"source": source, "version": version, "parameters": parameters}


def _dependency(upstream):
    source, version = upstream
    return {"requirement_index": 0, "source": source, "version": version}


def _prompt(contract):
    return {"prompt_version": contract.PROMPT_VERSION, "prompt_sha256": contract.PROMPT_SHA256}


def _ise_category(reference):
    length = len("".join(reference.split())) if isinstance(reference, str) else 0
    if not length:
        raise ValueError("跟读题缺少参考文本")
    if length == 1 or length > 40:
        category = "read_syllable" if length == 1 else "read_chapter"
        raise ValueError(f"trial_2026 当前不支持该跟读题所需的 ISE 类别 {category}")
    return "read_word" if length <= 4 else "read_sentence"


def _ise_settings(reference):
    category = _ise_category(reference)
    return {
        "category": category,
        "group": "pupil",
        "grade": "junior" if category == "read_sentence" else None,
    }


def _require_env(*names):
    missing = [name for name in names if not os.environ.get(name, "").strip()]
    if missing:
        raise ValueError("缺少评价服务配置 " + "、".join(missing))


def _audio_spec():
    tools = AudioTools()
    try:
        return asdict(
            AudioSpec("wav", "pcm_s16le", 16000, 1, "1", tools.version(), tools.version(probe=True))
        )
    except AudioError as exc:
        raise ValueError(f"无法获取正式评价的 FFmpeg 或 FFprobe 版本（{exc.code}）") from exc


def _asr_settings():
    from app.evaluation.dashscope_asr import process_requirement

    _require_env("DASHSCOPE_API_KEY", "DASHSCOPE_REGION", "DASHSCOPE_WORKSPACE")
    try:
        requirement = process_requirement(
            AudioTools(),
            os.environ["DASHSCOPE_REGION"].strip(),
            os.environ["DASHSCOPE_WORKSPACE"].strip(),
        )
    except AudioError as exc:
        raise ValueError(f"无法获取正式评价的 FFmpeg 或 FFprobe 版本（{exc.code}）") from exc
    except ValueError:
        raise ValueError("DASHSCOPE_REGION 或 DASHSCOPE_WORKSPACE 配置无效") from None
    return requirement["parameters"]


def _check_runtime_text(session):
    from app.evaluation.provider_config import CredentialUnavailable, resolve

    try:
        resolve(session)
    except CredentialUnavailable:
        raise ValueError("正式文本评价缺少可用的全局供应商配置或凭据") from None


def _speaking_text(asr):
    from app.evaluation import speaking_text_contract

    model = os.environ.get("TRIAL_2026_SPEAKING_TEXT_MODEL", "qwen-plus").strip()
    common = {
        **_prompt(speaking_text_contract),
        "model": model,
        "temperature": 1,
        "max_tokens": 2048,
        "response_format": "json_object",
    }
    if model in speaking_text.QWEN_MODELS:
        region, workspace = asr["region"], asr["workspace"]
        source = speaking_text.QWEN_SOURCE
        parameters = {
            **common,
            "provider": "dashscope",
            "api_version": "dashscope-chat-json-v1",
            "endpoint": f"https://{workspace}.{region}.maas.aliyuncs.com/api/v1",
            "region": region,
            "workspace": workspace,
            "enable_thinking": False,
        }
    elif model in speaking_text.DEEPSEEK_MODELS:
        _require_env("DEEPSEEK_API_KEY")
        source = speaking_text.DEEPSEEK_SOURCE
        parameters = {
            **common,
            "provider": "deepseek",
            "api_version": "deepseek-chat-json-v1",
            "endpoint": speaking_text.DEEPSEEK_ENDPOINT,
            "thinking": "disabled",
        }
    else:
        raise ValueError("TRIAL_2026_SPEAKING_TEXT_MODEL 不是当前合同支持的模型")
    return _requirement((source, speaking_text.VERSION), parameters)


class Trial2026:
    plugin_id = "trial_2026"
    implementation_version = "1.0.0"
    display_name = "2026 普通话能力试测"
    selectable = True
    task_types = frozenset(_SOURCES)
    validate_paper_structure = staticmethod(validate_paper_structure)

    def resolve_requirements(self, revision, session):
        from app.evaluation import dialogue_text_contract, qa_formal_text_contract

        task_type = revision.task_type
        sources = _SOURCES.get(task_type)
        if sources is None:
            raise ValueError("trial_2026 不支持该题型")
        if task_type == "instruction":
            return []
        if task_type == "repetition":
            settings = _ise_settings(revision.reference_answer)
            _require_env("IFLYTEK_ISE_APP_ID", "IFLYTEK_ISE_API_KEY", "IFLYTEK_ISE_API_SECRET")
            return [_requirement(sources[0], {**settings, "audio_spec": _audio_spec()})]
        if task_type == "dialogue":
            _check_runtime_text(session)
            return [
                _requirement(sources[0], _prompt(dialogue_text_contract)),
                _requirement(
                    sources[1],
                    {**dialogue_acoustic_contract.PARAMETERS, "audio_spec": _audio_spec()},
                ),
            ]
        asr = _asr_settings()
        spec = asr["audio_spec"]
        if task_type == "qa":
            _check_runtime_text(session)
            return [
                _requirement(sources[0], asr),
                {
                    **_requirement(sources[1], _prompt(qa_formal_text_contract)),
                    "depends_on": _dependency(sources[0]),
                },
                _requirement(sources[2], {**qa_acoustic_contract.PARAMETERS, "audio_spec": spec}),
            ]
        return [
            _requirement(
                sources[0],
                {
                    **asr,
                    "provider": speaking_qwen_contract.PROVIDER,
                    "processing_version": spec["processing_version"],
                    "confirmed_no_text": False,
                },
            ),
            {**_speaking_text(asr), "depends_on": _dependency(sources[0])},
            _requirement(
                sources[2],
                {
                    **qa_acoustic_contract.PARAMETERS,
                    "algorithm": speaking_acoustic_contract.ALGORITHM_V2,
                    "audio_spec": spec,
                    "processing_version": spec["processing_version"],
                },
            ),
        ]

    def matches_requirements(self, revision, requirements):
        """Check source composition and fixed policy after Registry validates contracts."""
        task_type = revision.task_type
        expected = _SOURCES.get(task_type)
        if expected is None or len(requirements) != len(expected):
            return False
        actual = tuple((req["source"], req["version"]) for req in requirements)
        if task_type == "speaking":
            if actual[1] not in {
                (speaking_text.QWEN_SOURCE, speaking_text.VERSION),
                (speaking_text.DEEPSEEK_SOURCE, speaking_text.VERSION),
            }:
                return False
            expected = (expected[0], actual[1], expected[2])
        if actual != expected:
            return False
        if task_type == "repetition":
            try:
                settings = _ise_settings(revision.reference_answer)
            except ValueError:
                return False
            return all(
                requirements[0]["parameters"][key] == value for key, value in settings.items()
            )
        if task_type in ("qa", "speaking"):
            asr = requirements[0]["parameters"]
            return (
                asr["language"] == "zh"
                and asr["enable_itn"] is True
                and requirements[1].get("depends_on") == _dependency(expected[0])
            )
        return True

    def score_task(self, task_context, raw_evaluations, submission_facts):
        from app.scoring.plugins.trial_2026 import task_scores

        score = {
            "instruction": task_scores.score_instruction,
            "repetition": task_scores.score_repetition,
            "qa": task_scores.score_qa,
            "speaking": task_scores.score_speaking,
            "dialogue": task_scores.score_dialogue,
        }.get(task_context.get("task_type"))
        if score is None:
            raise ValueError("trial_2026 不支持该题型")
        return score(task_context, raw_evaluations, submission_facts)

    def score_paper(self, _paper_context, task_scores):
        return calculate_paper_score(task_scores)

    def apply_override(self, task_context, automatic_result, override_value):
        from app.scoring.plugins.trial_2026 import task_scores

        apply = {
            "instruction": task_scores.apply_instruction_override,
            "repetition": task_scores.apply_repetition_override,
            "qa": task_scores.apply_qa_override,
            "speaking": task_scores.apply_speaking_override,
            "dialogue": task_scores.apply_dialogue_override,
        }.get(task_context.get("task_type"))
        if apply is None:
            raise ValueError("trial_2026 不支持该题型")
        return apply(task_context, automatic_result, override_value)
