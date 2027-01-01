"""Static scoring and validated evaluation contracts."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.evaluation import (
    dialogue_acoustic_contract,
    qa_acoustic_contract,
    speaking_acoustic_contract,
)
from app.evaluation.asr_contract import SOURCE as QWEN_ASR_SOURCE
from app.evaluation.asr_contract import VERSION as QWEN_ASR_VERSION
from app.evaluation.asr_contract import recognition_result as qwen_asr_recognition_result
from app.evaluation.asr_contract import valid_parameters as valid_qwen_asr_parameters
from app.evaluation.speaking_acoustic_contract import SOURCE as ACOUSTIC_SOURCE
from app.evaluation.speaking_acoustic_contract import VERSION as ACOUSTIC_VERSION
from app.evaluation.speaking_acoustic_contract import valid_consumption as acoustic_consumption
from app.evaluation.speaking_acoustic_contract import valid_parameters as acoustic_parameters
from app.evaluation.speaking_qwen_contract import SOURCE as SPEAKING_QWEN_SOURCE
from app.evaluation.speaking_qwen_contract import VERSION as SPEAKING_QWEN_VERSION
from app.evaluation.speaking_qwen_contract import valid_full_consumption, valid_parameters
from app.evaluation.speaking_qwen_contract import validate_result as speaking_qwen_result
from app.evaluation.speaking_text_execution_contract import DEEPSEEK_SOURCE, QWEN_SOURCE
from app.evaluation.speaking_text_execution_contract import VERSION as SPEAKING_TEXT_VERSION
from app.evaluation.speaking_text_execution_contract import (
    review_recommendation as speaking_text_review,
)
from app.evaluation.speaking_text_execution_contract import (
    supports_source as speaking_text_supports_source,
)
from app.evaluation.speaking_text_execution_contract import (
    valid_consumption as speaking_text_consumption,
)
from app.scoring.plugins.trial_2026.plugin import Trial2026


class ScoringUnavailable(ValueError):
    """The frozen scoring or evaluation capability is unavailable."""


class ScoringPlugin(Protocol):
    plugin_id: str
    implementation_version: str
    display_name: str
    selectable: bool

    def score_task(self, task_context: Any, raw_evaluations: Any, submission_facts: Any) -> Any: ...
    def score_paper(self, paper_context: Any, task_scores: Any) -> Any: ...


@dataclass(frozen=True)
class EvaluationContract:
    source: str
    version: str
    task_types: frozenset[str]
    validate_parameters: Callable[[Mapping[str, Any]], bool]
    review_recommendation: Callable[[Mapping[str, Any]], bool] | bool | None = None
    recognition_result: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    accepts_no_text: bool | None = None
    speaking_consumption_validator: (
        Callable[
            [
                Mapping[str, Any],
                Mapping[str, Any],
                Mapping[str, Any],
                Mapping[str, Any] | None,
                Mapping[str, Any] | None,
            ],
            bool,
        ]
        | None
    ) = None
    speaking_recognition_result: Callable[..., Mapping[str, Any]] | None = None


class Registry:
    def __init__(
        self, plugins: Sequence[ScoringPlugin] = (), contracts: Sequence[EvaluationContract] = ()
    ):
        self._plugins = {(p.plugin_id, p.implementation_version): p for p in plugins}
        self._contracts = {(c.source, c.version): c for c in contracts}
        self._requirements = {}
        if any(
            (c.recognition_result is not None and not callable(c.recognition_result))
            or (
                c.speaking_recognition_result is not None
                and not callable(c.speaking_recognition_result)
            )
            or (c.accepts_no_text is not None and type(c.accepts_no_text) is not bool)
            or (
                c.speaking_consumption_validator is not None
                and not callable(c.speaking_consumption_validator)
            )
            for c in contracts
        ):
            raise ValueError("Invalid recognition dependency contract")
        if len(self._plugins) != len(plugins) or len(self._contracts) != len(contracts):
            raise ValueError("Duplicate registry identity")
        for plugin in plugins:
            if (
                not plugin.plugin_id
                or not plugin.implementation_version
                or not plugin.display_name
                or not callable(getattr(plugin, "score_task", None))
                or not callable(getattr(plugin, "score_paper", None))
            ):
                raise ValueError("Invalid scoring plugin contract")
            if callable(getattr(plugin, "resolve_requirements", None)):
                if (
                    not callable(getattr(plugin, "matches_requirements", None))
                    or not plugin.task_types
                ):
                    raise ValueError("Invalid per-entry scoring plugin contract")
            else:
                self._requirements[(plugin.plugin_id, plugin.implementation_version)] = json.dumps(
                    plugin.evaluation_requirements, allow_nan=False
                )

    def resolve(self, plugin_id: str, version: str) -> ScoringPlugin | None:
        return self._plugins.get((plugin_id, version))

    def selectable_plugins(self) -> tuple[ScoringPlugin, ...]:
        return tuple(plugin for plugin in self._plugins.values() if plugin.selectable)

    def requirements_for(self, plugin_id: str, version: str, task_type: str) -> list | None:
        requirements = json.loads(self._requirements[(plugin_id, version)])
        return requirements.get(task_type)

    def task_types_for(self, plugin_id: str, version: str) -> set[str]:
        if (plugin_id, version) in self._requirements:
            return set(json.loads(self._requirements[(plugin_id, version)]))
        return set(self._plugins[(plugin_id, version)].task_types)

    def requirements_for_publication(self, plugin_id, version, revision, session):
        plugin = self._plugins[(plugin_id, version)]
        resolve = getattr(plugin, "resolve_requirements", None)
        if callable(resolve):
            return resolve(revision, session)
        return self.requirements_for(plugin_id, version, revision.task_type)

    def matches_frozen_plan(
        self, plugin_id, version, revision, requirements, *, publishing_inherited=False
    ):
        plugin = self.resolve(plugin_id, version)
        if plugin is None or not self.valid_plan(revision.task_type, requirements):
            return False
        matches = getattr(plugin, "matches_requirements", None)
        if callable(matches):
            return matches(revision, requirements)
        # Copying a historical static plan keeps its original declared sources.
        return publishing_inherited or (
            self.requirements_for(plugin_id, version, revision.task_type) == requirements
        )

    def supports(self, task_type: str, requirement: Mapping[str, Any]) -> bool:
        if set(requirement) not in (
            {"source", "version", "parameters"},
            {"source", "version", "parameters", "depends_on"},
        ):
            return False
        source, version, params = (
            requirement["source"],
            requirement["version"],
            requirement["parameters"],
        )
        if (
            not isinstance(source, str)
            or not isinstance(version, str)
            or not isinstance(params, dict)
        ):
            return False
        contract = self._contracts.get((source, version))
        if (
            contract is None
            or task_type not in contract.task_types
            or (task_type == "speaking" and not callable(contract.speaking_consumption_validator))
            or not contract.validate_parameters(params)
        ):
            return False
        dependent = "depends_on" in requirement
        return (
            (type(contract.accepts_no_text) is bool)
            if dependent
            else contract.accepts_no_text is None
        )

    def valid_dependency(self, task_type: str, requirements: list, index: int) -> bool:
        req = requirements[index]
        if "depends_on" not in req:
            return True
        ref = req["depends_on"]
        if (
            not isinstance(ref, dict)
            or set(ref) != {"requirement_index", "source", "version"}
            or type(ref["requirement_index"]) is not int
            or not isinstance(ref["source"], str)
            or not isinstance(ref["version"], str)
        ):
            return False
        upstream_index = ref["requirement_index"]
        if upstream_index < 0 or upstream_index >= len(requirements) or upstream_index == index:
            return False
        upstream = requirements[upstream_index]
        if (
            not isinstance(upstream, dict)
            or "depends_on" in upstream
            or (upstream.get("source"), upstream.get("version")) != (ref["source"], ref["version"])
            or not self.supports(task_type, upstream)
        ):
            return False
        if (req.get("source"), req.get("version")) == ("qa-text-evaluation", "1") and (
            ref["source"],
            ref["version"],
        ) != (QWEN_ASR_SOURCE, QWEN_ASR_VERSION):
            return False
        contract = self._contracts.get((ref["source"], ref["version"]))
        return contract is not None and (
            callable(contract.recognition_result)
            or (task_type == "speaking" and callable(contract.speaking_recognition_result))
        )

    def valid_plan(self, task_type: str, requirements: Any) -> bool:
        return isinstance(requirements, list) and all(
            isinstance(req, dict)
            and self.supports(task_type, req)
            and self.valid_dependency(task_type, requirements, index)
            for index, req in enumerate(requirements)
        )

    def recognition_contract(self, requirement: Mapping[str, Any]) -> bool:
        contract = self._contracts.get((requirement["source"], requirement["version"]))
        return bool(
            contract and (contract.recognition_result or contract.speaking_recognition_result)
        )

    def validate_speaking_consumption(
        self, requirement, source, consumption, upstream=None, payload=None
    ):
        contract = self._contracts.get((requirement["source"], requirement["version"]))
        return bool(
            contract
            and contract.speaking_consumption_validator
            and isinstance(consumption, dict)
            and consumption
            and contract.speaking_consumption_validator(
                source, consumption, requirement, upstream, payload
            )
            is True
        )

    def recognition_result(
        self,
        requirement: Mapping[str, Any],
        payload: Mapping[str, Any],
        *,
        speaking_source=None,
        speaking_consumption=None,
        provider=None,
        model=None,
    ) -> dict:
        contract = self._contracts[(requirement["source"], requirement["version"])]
        if speaking_source is not None and contract.speaking_recognition_result is not None:
            if speaking_consumption is None:
                raise ValueError("Speaking recognition requires frozen source and consumption")
            return contract.speaking_recognition_result(
                payload, requirement, speaking_source, speaking_consumption, provider, model
            )
        if contract.recognition_result is None:
            raise ValueError("Recognition result is incompatible with input")
        result = contract.recognition_result(payload)
        if (
            not isinstance(result, dict)
            or set(result) != {"status", "text"}
            or not (
                (
                    result["status"] == "TEXT"
                    and isinstance(result["text"], str)
                    and result["text"].strip()
                )
                or (result["status"] == "NO_TEXT" and result["text"] is None)
            )
        ):
            raise ValueError("Invalid recognition result")
        return result

    def accepts_no_text(self, requirement: Mapping[str, Any]) -> bool:
        contract = self._contracts[(requirement["source"], requirement["version"])]
        return contract.accepts_no_text is True

    def review_recommendation(
        self, requirement: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> bool | None:
        contract = self._contracts.get((requirement["source"], requirement["version"]))
        if contract is None:
            return None
        if contract.review_recommendation is None:
            return None
        if contract.review_recommendation is False:
            return False
        if not callable(contract.review_recommendation):
            raise TypeError("Invalid review recommendation contract")
        result = contract.review_recommendation(payload)
        if type(result) is not bool:
            raise ValueError("Review recommendation contract must return a boolean")
        return result


QWEN_ASR_CONTRACT = EvaluationContract(
    QWEN_ASR_SOURCE,
    QWEN_ASR_VERSION,
    frozenset({"qa"}),
    valid_qwen_asr_parameters,
    False,
    recognition_result=qwen_asr_recognition_result,
)
SPEAKING_QWEN_ASR_CONTRACT = EvaluationContract(
    SPEAKING_QWEN_SOURCE,
    SPEAKING_QWEN_VERSION,
    frozenset({"speaking"}),
    valid_parameters,
    False,
    speaking_consumption_validator=valid_full_consumption,
    speaking_recognition_result=speaking_qwen_result,
)
SPEAKING_TEXT_CONTRACTS = [
    EvaluationContract(
        source,
        SPEAKING_TEXT_VERSION,
        frozenset({"speaking"}),
        lambda params, source=source: speaking_text_supports_source(params, source),
        speaking_text_review,
        accepts_no_text=True,
        speaking_consumption_validator=speaking_text_consumption,
    )
    for source in (QWEN_SOURCE, DEEPSEEK_SOURCE)
]


def _qa_formal_parameters(params):
    from app.evaluation.qa_formal_text_contract import valid_parameters

    return valid_parameters(params)


def _ise_parameters(params):
    from app.evaluation.iflytek_ise import valid_parameters

    return valid_parameters(params)


ISE_REPETITION_CONTRACT = EvaluationContract(
    "iflytek-ise", "1", frozenset({"repetition"}), _ise_parameters, False
)


QA_FORMAL_TEXT_CONTRACT = EvaluationContract(
    "qa-text-evaluation",
    "1",
    frozenset({"qa"}),
    _qa_formal_parameters,
    lambda payload: payload["evaluation"]["review_recommended"],
    accepts_no_text=False,
)

QA_ACOUSTIC_CONTRACT = EvaluationContract(
    qa_acoustic_contract.SOURCE,
    qa_acoustic_contract.VERSION,
    frozenset({"qa"}),
    qa_acoustic_contract.valid_parameters,
    qa_acoustic_contract.review_recommendation,
)


SPEAKING_ACOUSTIC_V2_CONTRACT = EvaluationContract(
    speaking_acoustic_contract.SOURCE,
    speaking_acoustic_contract.VERSION_V2,
    frozenset({"speaking"}),
    lambda params: speaking_acoustic_contract.valid_parameters(
        params, speaking_acoustic_contract.VERSION_V2
    ),
    speaking_acoustic_contract.review_recommendation,
    speaking_consumption_validator=acoustic_consumption,
)


def _dialogue_text_parameters(params):
    from app.evaluation.dialogue_text_contract import valid_parameters

    return valid_parameters(params)


DIALOGUE_TEXT_CONTRACT = EvaluationContract(
    "dialogue-text-evaluation",
    "1",
    frozenset({"dialogue"}),
    _dialogue_text_parameters,
    lambda payload: payload["evaluation"]["review_recommended"],
)


DIALOGUE_ACOUSTIC_CONTRACT = EvaluationContract(
    dialogue_acoustic_contract.SOURCE,
    dialogue_acoustic_contract.VERSION,
    frozenset({"dialogue"}),
    dialogue_acoustic_contract.valid_parameters,
    dialogue_acoustic_contract.review_recommendation,
)


PRODUCTION_REGISTRY = Registry(
    plugins=[Trial2026()],
    contracts=[
        QWEN_ASR_CONTRACT,
        ISE_REPETITION_CONTRACT,
        QA_FORMAL_TEXT_CONTRACT,
        DIALOGUE_TEXT_CONTRACT,
        DIALOGUE_ACOUSTIC_CONTRACT,
        QA_ACOUSTIC_CONTRACT,
        SPEAKING_ACOUSTIC_V2_CONTRACT,
        SPEAKING_QWEN_ASR_CONTRACT,
        *SPEAKING_TEXT_CONTRACTS,
        EvaluationContract(
            ACOUSTIC_SOURCE,
            ACOUSTIC_VERSION,
            frozenset({"speaking"}),
            acoustic_parameters,
            speaking_consumption_validator=acoustic_consumption,
        ),
    ],
)
