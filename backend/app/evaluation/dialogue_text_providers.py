"""Run one formal Dialogue text evaluation using the selected chat provider."""

import json
from dataclasses import dataclass, field

from app.evaluation import dialogue_text_contract as business
from app.evaluation import provider_config
from app.evaluation.chat import ChatClient, execution_snapshot
from app.evaluation.speaking_text_providers import _safe_id
from app.evaluation.worker import AdapterResult, KnownFailure


@dataclass(frozen=True)
class BoundDialogueText:
    snapshot: dict
    key: str = field(repr=False)
    timeout: float = 60
    client_factory: object = field(default=None, repr=False, compare=False)

    def evaluate(self, inputs, requirement):
        if not any(turn["semantic"] == "TRANSCRIBED" for turn in inputs.payload["turns"]):
            raise KnownFailure("LLM_INSUFFICIENT_EVIDENCE")
        messages = [
            {"role": "system", "content": business.PROMPT},
            {
                "role": "user",
                "content": json.dumps(inputs.payload, ensure_ascii=False, allow_nan=False),
            },
        ]
        profile = self.snapshot
        reply = ChatClient(profile, self.key, self.timeout, self.client_factory).complete(messages)
        invalid = AdapterResult(
            payload={"invalid": True}, provider=profile["provider"], model=profile["model"]
        )
        if (
            reply is None
            or (reply.model is not None and reply.model != profile["model"])
            or not isinstance(reply.content, str)
            or self.key in reply.content
        ):
            return invalid
        try:
            result = business.parse_result(reply.content)
        except business.InsufficientEvidence:
            raise KnownFailure("LLM_INSUFFICIENT_EVIDENCE") from None
        except (TypeError, ValueError):
            return invalid
        request_id = _safe_id(reply.request_id)
        return AdapterResult(
            payload={
                "contract": {"source": business.SOURCE, "version": business.VERSION},
                "prompt_version": business.PROMPT_VERSION,
                "prompt_sha256": business.PROMPT_SHA256,
                "evaluation": result,
                "request_id": request_id if request_id and self.key not in request_id else None,
                "provider_model": _safe_id(reply.model),
                "usage": reply.usage,
            },
            provider=profile["provider"],
            model=profile["model"],
            engine_version=profile["api_version"],
        )

    def validate_result(self, result, requirement):
        payload = result.payload
        return (
            (result.provider, result.model, result.engine_version)
            == (self.snapshot["provider"], self.snapshot["model"], self.snapshot["api_version"])
            and set(payload)
            == {
                "contract",
                "prompt_version",
                "prompt_sha256",
                "evaluation",
                "request_id",
                "provider_model",
                "usage",
            }
            and payload["contract"] == {"source": business.SOURCE, "version": business.VERSION}
            and payload["prompt_version"] == business.PROMPT_VERSION
            and payload["prompt_sha256"] == business.PROMPT_SHA256
            and business.valid_result(payload["evaluation"])
        )


class DynamicDialogueText:
    resolve_inputs = staticmethod(business.resolve_inputs)

    def __init__(self, *, client_factories=None, timeout=60):
        self.client_factories = client_factories or {}
        self.timeout = timeout

    def prepare_execution(self, session, now):
        config, credential, key = provider_config.resolve(session)
        snapshot = execution_snapshot(config, credential, now, evaluation="dialogue")
        return snapshot, BoundDialogueText(
            snapshot, key, self.timeout, self.client_factories.get(config.provider)
        )
