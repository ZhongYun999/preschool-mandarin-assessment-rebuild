"""Non-scoring registry for explicitly configured local Speaking evaluations."""

from copy import deepcopy

from sqlalchemy.orm import Session

from app.evaluation import provider_config
from app.evaluation.speaking_qwen_contract import SOURCE as ASR_SOURCE
from app.evaluation.speaking_qwen_contract import VERSION as ASR_VERSION
from app.evaluation.speaking_text_execution_contract import DEEPSEEK_SOURCE, QWEN_SOURCE
from app.evaluation.speaking_text_execution_contract import VERSION as TEXT_VERSION
from app.evaluation.speaking_text_providers import DeepSeekSpeakingText
from app.evaluation.worker import KnownFailure
from app.scoring.registry import SPEAKING_QWEN_ASR_CONTRACT, SPEAKING_TEXT_CONTRACTS, Registry


class SpeakingTestPlugin:
    plugin_id = "local-speaking-evaluation"
    display_name = "本地 Speaking 评价联调（不计分）"
    selectable = True

    def __init__(self, version, requirements):
        self.implementation_version = version
        self.evaluation_requirements = {"speaking": deepcopy(requirements)}

    def score_task(self, *args):
        raise RuntimeError("Local evaluation does not calculate scores")

    def score_paper(self, *args):
        raise RuntimeError("Local evaluation does not calculate scores")


def speaking_registry(version, asr_parameters, text_parameters):
    """Freeze supplied, validated provider profiles; credentials never enter a plan."""
    provider = text_parameters.get("provider")
    source = {"dashscope": QWEN_SOURCE, "deepseek": DEEPSEEK_SOURCE}.get(provider)
    requirements = [
        {"source": ASR_SOURCE, "version": ASR_VERSION, "parameters": deepcopy(asr_parameters)},
        {
            "source": source,
            "version": TEXT_VERSION,
            "parameters": deepcopy(text_parameters),
            "depends_on": {"requirement_index": 0, "source": ASR_SOURCE, "version": ASR_VERSION},
        },
    ]
    registry = Registry(
        [SpeakingTestPlugin(version, requirements)],
        [SPEAKING_QWEN_ASR_CONTRACT, *SPEAKING_TEXT_CONTRACTS],
    )
    if not registry.valid_plan("speaking", requirements):
        raise ValueError("Invalid Speaking evaluation profiles")
    return registry


def configured_deepseek_adapter(engine, model):
    """Use the existing enabled global credential without copying it to the plan."""

    def key_provider():
        try:
            with Session(engine) as session, session.begin():
                config, _, key = provider_config.resolve(session)
                if config.provider != "deepseek" or config.model != model:
                    raise KnownFailure("LLM_CONTRACT_UNAVAILABLE")
                return key
        except provider_config.CredentialUnavailable:
            raise KnownFailure("LLM_CREDENTIALS_MISSING") from None

    return DeepSeekSpeakingText(key_provider=key_provider)
