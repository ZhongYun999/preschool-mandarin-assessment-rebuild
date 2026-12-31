"""Provider-independent QA adapter with execution-bound provider credentials."""

import json
from dataclasses import dataclass, field

from app.evaluation import provider_config
from app.evaluation import qa_formal_text_contract as business
from app.evaluation.chat import ChatClient, endpoint
from app.evaluation.speaking_text_providers import _safe_id
from app.evaluation.worker import AdapterResult, KnownFailure


@dataclass(frozen=True)
class BoundQAAdapter:
    snapshot: dict
    key: str = field(repr=False)
    timeout: float = 60
    client_factory: object = field(default=None, repr=False, compare=False)

    def evaluate(self, inputs, requirement):
        p = self.snapshot
        asr = inputs.payload.get("asr")
        identity = inputs.refs.get("asr")
        dep = requirement.get("depends_on", {})
        if (
            not isinstance(asr, dict)
            or asr.get("status") != "TEXT"
            or not isinstance(asr.get("text"), str)
            or not asr["text"].strip()
            or not isinstance(identity, dict)
            or identity.get("source") != dep.get("source")
            or identity.get("version") != dep.get("version")
            or not all(
                identity.get(k)
                for k in (
                    "job_id",
                    "evaluation_id",
                    "input_fingerprint",
                    "submission_id",
                    "paper_entry_id",
                    "task_revision_id",
                    "recording_id",
                )
            )
        ):
            raise KnownFailure("LLM_ASR_INPUT_INVALID")
        data = json.dumps(
            {"task": inputs.payload["context"], "asr_text": asr["text"]},
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
        )
        messages = [
            {"role": "system", "content": inputs.payload["system_prompt"]},
            {"role": "user", "content": data},
        ]
        reply = ChatClient(p, self.key, self.timeout, self.client_factory).complete(messages)
        if reply is None:
            return AdapterResult(
                payload={"invalid": True}, provider=p["provider"], model=p["model"]
            )
        return self._result(reply.content, requirement, reply.request_id, reply.usage, reply.model)

    def _result(self, content, requirement, request_id, usage, reported_model):
        p = self.snapshot
        if reported_model is not None and reported_model != p["model"]:
            return AdapterResult(
                payload={"invalid": True}, provider=p["provider"], model=p["model"]
            )
        try:
            evaluation = business.parse_result(content)
        except business.InsufficientEvidence:
            raise KnownFailure("LLM_INSUFFICIENT_EVIDENCE") from None
        except (ValueError, TypeError):
            return AdapterResult(
                payload={"invalid": True}, provider=p["provider"], model=p["model"]
            )
        return AdapterResult(
            payload={
                "evaluation": evaluation,
                "prompt_version": business.PROMPT_VERSION,
                "prompt_sha256": business.PROMPT_SHA256,
                "contract": {"source": business.SOURCE, "version": business.VERSION},
                "request_id": _safe_id(request_id),
                "provider_model": _safe_id(reported_model),
                "usage": usage,
            },
            provider=p["provider"],
            model=p["model"],
            engine_version=p["api_version"],
        )

    def validate_result(self, result, requirement):
        payload = result.payload
        return (
            result.provider == self.snapshot["provider"]
            and result.model == self.snapshot["model"]
            and isinstance(payload, dict)
            and set(payload)
            == {
                "evaluation",
                "prompt_version",
                "prompt_sha256",
                "contract",
                "request_id",
                "provider_model",
                "usage",
            }
            and payload["contract"] == {"source": business.SOURCE, "version": business.VERSION}
            and payload["prompt_version"] == business.PROMPT_VERSION
            and payload["prompt_sha256"] == business.PROMPT_SHA256
            and business.valid_result(payload["evaluation"])
        )


class DynamicQAText:
    def __init__(self, *, client_factories=None, timeout=60):
        self.client_factories = client_factories or {}
        self.timeout = timeout

    resolve_inputs = staticmethod(business.resolve_inputs)

    def prepare_execution(self, session, now):
        config, credential, key = provider_config.resolve(session)
        snapshot = {
            "provider": config.provider,
            "model": config.model,
            "execution_contract": f"{config.provider}-qa-text/1",
            "endpoint": endpoint(config),
            "api_version": "dashscope-chat-json-v1"
            if config.provider == "dashscope"
            else "deepseek-chat-json-v1",
            "region": config.region,
            "workspace": config.workspace,
            "request_parameters": {
                "temperature": 1,
                "max_tokens": 2048,
                "response_format": {"type": "json_object"},
                "stream": False,
                **(
                    {"enable_thinking": False}
                    if config.provider == "dashscope"
                    else {"thinking": {"type": "disabled"}}
                ),
            },
            "config_revision": config.revision,
            "config_id": str(config.config_id),
            "credential_id": str(credential.credential_id),
            "credential_version": credential.version,
            "started_at": now.isoformat(),
        }
        return snapshot, BoundQAAdapter(
            snapshot, key, self.timeout, self.client_factories.get(config.provider)
        )


def run_qa_once(engine, *, asr_adapter, lease, batch_size, recording_store=None):
    """Run the declared QA business sources with the production registry."""
    from app.evaluation.asr_contract import SOURCE as ASR_SOURCE
    from app.evaluation.asr_contract import VERSION as ASR_VERSION
    from app.evaluation.worker import run_once
    from app.scoring.registry import PRODUCTION_REGISTRY

    return run_once(
        engine,
        registry=PRODUCTION_REGISTRY,
        adapters={
            (ASR_SOURCE, ASR_VERSION): asr_adapter,
            (business.SOURCE, business.VERSION): DynamicQAText(),
        },
        lease=lease,
        batch_size=batch_size,
        recording_store=recording_store,
    )
