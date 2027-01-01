"""Single-request chat transport shared by runtime dialogue and QA evaluation."""

from dataclasses import dataclass, field

import httpx

from app.evaluation.qwen_qa_text import _failure as qwen_failure
from app.evaluation.speaking_text_providers import _usage
from app.evaluation.worker import KnownFailure


def endpoint(config):
    if config.provider == "dashscope":
        return f"https://{config.workspace}.{config.region}.maas.aliyuncs.com/api/v1"
    if config.provider == "deepseek":
        return "https://api.deepseek.com/chat/completions"
    raise ValueError("Unsupported chat provider")


def execution_snapshot(config, credential, now, *, evaluation):
    return {
        "provider": config.provider,
        "model": config.model,
        "execution_contract": f"{config.provider}-{evaluation}-text/1",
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


@dataclass(frozen=True)
class ChatReply:
    content: str
    request_id: str | None
    usage: dict
    model: str | None


@dataclass(frozen=True)
class ChatClient:
    snapshot: dict
    key: str = field(repr=False)
    timeout: float = 60
    client_factory: object = field(default=None, repr=False, compare=False)

    def complete(self, messages) -> ChatReply | None:
        if self.snapshot["provider"] == "deepseek":
            return self._deepseek(messages)
        return self._qwen(messages)

    def _deepseek(self, messages):
        p = self.snapshot
        try:
            with (self.client_factory or httpx.Client)(
                timeout=self.timeout, trust_env=False, follow_redirects=False
            ) as client:
                response = client.post(
                    p["endpoint"],
                    headers={"Authorization": f"Bearer {self.key}"},
                    json={
                        "model": p["model"],
                        "messages": messages,
                        **p["request_parameters"],
                    },
                )
        except httpx.RequestError:
            raise RuntimeError("LLM external outcome unknown") from None
        if response.status_code >= 500 or response.status_code in (408, 409):
            raise RuntimeError("LLM external outcome unknown")
        if response.status_code != 200:
            code = {
                400: "LLM_REQUEST_REJECTED",
                401: "LLM_AUTHENTICATION",
                402: "LLM_QUOTA",
                403: "LLM_PERMISSION",
                404: "LLM_MODEL_UNAVAILABLE",
                422: "LLM_REQUEST_REJECTED",
                429: "LLM_RATE_LIMIT",
            }.get(response.status_code)
            if code:
                raise KnownFailure(code)
            raise RuntimeError("LLM external outcome unknown")
        try:
            body = response.json()
            choices = body["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError
            choice = choices[0]
            message = choice["message"]
            if (
                choice["finish_reason"] != "stop"
                or message["role"] != "assistant"
                or message.get("refusal")
            ):
                raise ValueError
            return ChatReply(
                message["content"],
                body.get("id"),
                _usage(body.get("usage"), ("prompt_tokens", "completion_tokens", "total_tokens")),
                body.get("model"),
            )
        except (KeyError, TypeError, ValueError):
            return None

    def _qwen(self, messages):
        import dashscope
        from dashscope import errors

        p = self.snapshot
        try:
            with (self.client_factory or dashscope.Client)(
                api_key=self.key,
                base_url=p["endpoint"],
                region=p["region"],
                workspace=p["workspace"],
                max_retries=0,
                timeout=self.timeout,
                raise_on_error=False,
            ) as client:
                response = client.chat.completions.create(
                    model=p["model"],
                    messages=messages,
                    **p["request_parameters"],
                    max_retries=0,
                    raw=True,
                )
        except errors.AuthenticationError:
            raise KnownFailure("LLM_AUTHENTICATION") from None
        except errors.PermissionDeniedError as exc:
            raise KnownFailure(
                "LLM_QUOTA" if exc.code in {"Arrearage", "insufficient_quota"} else "LLM_PERMISSION"
            ) from None
        except errors.BadRequestError as exc:
            raise KnownFailure(qwen_failure(400, exc.code) or "LLM_REQUEST_REJECTED") from None
        except errors.NotFoundError:
            raise KnownFailure("LLM_MODEL_UNAVAILABLE") from None
        except errors.RateLimitError as exc:
            raise KnownFailure(
                "LLM_QUOTA"
                if exc.code in {"insufficient_quota", "Throttling.AllocationQuota"}
                else "LLM_RATE_LIMIT"
            ) from None
        except (errors.APITimeoutError, errors.APIConnectionError):
            raise RuntimeError("LLM external outcome unknown") from None
        status = response.status_code
        if status >= 500 or status in (408, 409):
            raise RuntimeError("LLM external outcome unknown")
        try:
            body = response.http_response.json()
            if not isinstance(body, dict):
                raise TypeError
        except (ValueError, TypeError):
            code = qwen_failure(status, None)
            if code:
                raise KnownFailure(code) from None
            return None
        code = body.get("code")
        if code is not None and not isinstance(code, str):
            return None
        if status != 200 or code:
            reason = qwen_failure(status, code)
            if reason:
                raise KnownFailure(reason)
            raise RuntimeError("LLM external outcome unknown")
        try:
            choices = body["output"]["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError
            choice = choices[0]
            message = choice["message"]
            if (
                choice["finish_reason"] != "stop"
                or message["role"] != "assistant"
                or message.get("refusal")
            ):
                raise ValueError
            return ChatReply(
                message["content"],
                body.get("request_id") or response.request_id,
                _usage(body.get("usage"), ("input_tokens", "output_tokens", "total_tokens")),
                body.get("model"),
            )
        except (KeyError, TypeError, ValueError):
            return None
