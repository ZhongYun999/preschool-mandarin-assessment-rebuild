"""DashScope CosyVoice adapter: one request, no implicit transport retries."""

import io
import os
import wave

from app.evaluation.dashscope_diagnostic import exception_diagnostic, supplier_diagnostic
from app.media.fixed_audio import AudioData


class TTSError(Exception):
    def __init__(self, category: str, *, uncertain: bool = False):
        super().__init__(category)
        self.category = category
        self.uncertain = uncertain


class DashScopeSynthesizer:
    def __init__(self, client_factory=None):
        self._factory = client_factory
        self.last_diagnostic = None

    @staticmethod
    def validate_settings(config: dict) -> None:
        permitted = {
            "provider",
            "model",
            "voice",
            "version",
            "speed",
            "format",
            "sample_rate",
            "region",
            "workspace",
        }
        if (
            set(config) - permitted
            or config.get("provider") != "dashscope"
            or config.get("version") != "cosyvoice-sdk-v2"
        ):
            raise TTSError("invalid_config")
        if (
            config.get("format") != "wav"
            or not isinstance(config.get("sample_rate"), int)
            or isinstance(config.get("sample_rate"), bool)
            or config["sample_rate"] <= 0
        ):
            raise TTSError("invalid_config")
        if (
            not isinstance(config.get("speed"), (int, float))
            or isinstance(config.get("speed"), bool)
            or not 0.5 <= config["speed"] <= 2
        ):
            raise TTSError("invalid_config")
        if any(
            not isinstance(config.get(k), str) or not config[k].strip() for k in ("model", "voice")
        ):
            raise TTSError("invalid_config")
        if any(
            k in config and (not isinstance(config[k], str) or not config[k].strip())
            for k in ("region", "workspace")
        ):
            raise TTSError("invalid_config")

    def validate(self, config: dict) -> None:
        self.validate_settings(config)
        if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
            raise TTSError("missing_credentials")

    def synthesize(self, source_text: str, config: dict) -> AudioData:
        self.validate(config)
        import dashscope
        from dashscope import errors

        factory = self._factory or dashscope.Client
        diagnostic = {"format": "pcm_s16le", "sample_rate": config["sample_rate"], "pcm_bytes": 0}
        self.last_diagnostic = diagnostic
        try:
            client = factory(
                api_key=os.environ["DASHSCOPE_API_KEY"],
                max_retries=0,
                region=config.get("region"),
                workspace=config.get("workspace"),
            )
            chunks = []
            finished = False
            with client.audio.tts.connect(
                model=config["model"],
                voice=config["voice"],
                format="pcm",
                sample_rate=config["sample_rate"],
                rate=config["speed"],
            ) as session:
                session.send_text(source_text)
                session.stop()
                for event in session.events():
                    if isinstance(event, bytes):
                        if finished:
                            raise TTSError("invalid_audio", uncertain=True)
                        chunks.append(event)
                        diagnostic["pcm_bytes"] += len(event)
                    elif isinstance(event, dict):
                        header = event.get("header")
                        if isinstance(header, dict):
                            trace = supplier_diagnostic(
                                request_id=header.get("request_id"),
                                credential=os.environ["DASHSCOPE_API_KEY"],
                            )
                            if trace["request_id"]:
                                diagnostic["request_id"] = trace["request_id"]
                            task = supplier_diagnostic(
                                request_id=header.get("task_id"),
                                credential=os.environ["DASHSCOPE_API_KEY"],
                            )
                            if task["request_id"]:
                                diagnostic["task_id"] = task["request_id"]
                            if header.get("event") == "task-finished":
                                finished = True
                diagnostic["task_finished"] = finished
            if not finished:
                raise TTSError("provider_unknown", uncertain=True)
            pcm = b"".join(chunks)
            if not pcm or len(pcm) % 2 or (pcm[:4] == b"RIFF" and pcm[8:12] == b"WAVE"):
                raise TTSError("invalid_audio", uncertain=True)
            output = io.BytesIO()
            with wave.open(output, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(config["sample_rate"])
                wav.writeframes(pcm)
            data = output.getvalue()
        except TTSError:
            raise
        except errors.AuthenticationError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError("authentication") from None
        except errors.PermissionDeniedError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError(
                "quota" if exc.code in {"Arrearage", "insufficient_quota"} else "permission"
            ) from None
        except errors.RateLimitError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError(
                "quota"
                if exc.code in {"insufficient_quota", "Throttling.AllocationQuota"}
                else "rate_limit"
            ) from None
        except errors.BadRequestError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError("invalid_config") from None
        except errors.APITimeoutError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError("timeout", uncertain=True) from None
        except errors.APIConnectionError as exc:
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError("network", uncertain=True) from None
        except Exception as exc:  # noqa: BLE001 - never expose SDK exception text or assume charge status
            diagnostic["provider"] = exception_diagnostic(exc, os.environ["DASHSCOPE_API_KEY"])
            raise TTSError("provider_unknown", uncertain=True) from None
        try:
            with wave.open(io.BytesIO(data), "rb") as f:
                if f.getframerate() != config["sample_rate"] or f.getnframes() <= 0:
                    raise ValueError("invalid waveform")
                expected = f.getnframes() * f.getnchannels() * f.getsampwidth()
                if len(f.readframes(f.getnframes())) != expected:
                    raise ValueError("truncated waveform")
        except (TypeError, ValueError, EOFError, wave.Error):
            raise TTSError("invalid_audio", uncertain=True) from None
        return AudioData(data, "audio/wav")
