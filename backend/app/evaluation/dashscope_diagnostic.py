"""Small, conservative redaction for DashScope ASR error facts."""

import re

_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_SENSITIVE = re.compile(
    r"(?i)(authorization|api[ _-]?key|secret|password|bearer|token|base64|"
    r"data:|https?://|wss?://|sk-[A-Za-z0-9_-]+|[A-Za-z0-9+/=_-]{40,})"
)


class ASROutcomeUnknown(RuntimeError):
    def __init__(self, diagnostic=None):
        super().__init__("ASR external outcome unknown")
        self.diagnostic = diagnostic


def supplier_diagnostic(*, code=None, message=None, request_id=None, status=None, credential=""):
    def identifier(value, *, provider_code=False):
        if (
            isinstance(value, str)
            and _IDENTIFIER.fullmatch(value)
            and (provider_code or not _SENSITIVE.search(value))
            and not value.lower().startswith("sk-")
            and not re.search(r"[A-Za-z0-9+/=_-]{40,}", value)
            and (not credential or credential not in value)
        ):
            return value
        return None

    if not isinstance(message, str) or (
        (credential and credential in message) or _SENSITIVE.search(message)
    ):
        message = None
    elif message:
        message = " ".join(message.split())[:512] or None
    return {
        "provider_code": identifier(code, provider_code=True),
        "message": message,
        "request_id": identifier(request_id),
        "http_status": status if type(status) is int and 100 <= status <= 599 else None,
    }


def exception_diagnostic(exc, credential):
    return supplier_diagnostic(
        code=getattr(exc, "code", None),
        message=getattr(exc, "message", None),
        request_id=getattr(exc, "request_id", None),
        status=getattr(exc, "status_code", None),
        credential=credential,
    )
