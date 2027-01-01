"""对话题正式消费入口。按当前配置运行，离线模式另见 dialogue_worker。"""

import argparse
import json
import os
from pathlib import Path
from uuid import UUID

from sqlalchemy.orm import Session

from app.database import create_database_engine
from app.evaluation import provider_config
from app.evaluation.chat import ChatClient, endpoint
from app.evaluation.dashscope_asr import DashScopeASR, process_requirement
from app.evaluation.worker import InputSnapshot, KnownFailure
from app.media.audio_inspection import AudioTools
from app.media.dashscope_tts import DashScopeSynthesizer, TTSError
from app.media.fixed_audio import AudioStore, validate_config
from app.media.recording_store import RecordingStore
from app.task_types.dialogue_worker import DialogueWorker


class QwenRecognition:
    def __init__(self, adapter, requirement):
        self.adapter = adapter
        self.requirement = requirement

    def recognize(self, recording):
        p = self.requirement["parameters"]
        inputs = InputSnapshot(
            refs={"endpoint": f"https://{p['workspace']}.{p['region']}.maas.aliyuncs.com/api/v1"},
            payload={"recording": recording},
        )
        try:
            result = self.adapter.evaluate(inputs, self.requirement)
        except KnownFailure as exc:
            if exc.code == "ASR_INVALID_RESPONSE":
                raise RuntimeError("ASR outcome unknown") from None
            raise
        if not self.adapter.validate_result(result, self.requirement):
            raise RuntimeError("ASR outcome unknown")
        # 该接口没有可靠的无人声证明。空转写不能作为 B 事实。
        if result.payload["status"] != "TEXT":
            raise KnownFailure("ASR_UNCONFIRMED_EMPTY")
        if os.environ["DASHSCOPE_API_KEY"].strip() in result.payload["text"]:
            raise KnownFailure("ASR_INVALID_RESPONSE")
        result.payload["audio_evidence"].pop("storage_ref", None)
        result.payload["parameters"] = p
        return result


class DialogueFollowup:
    def __init__(self, engine):
        self.engine = engine

    def generate(self, context):
        try:
            with Session(self.engine) as db, db.begin():
                config, _, key = provider_config.resolve(db)
                qwen = config.provider == "dashscope"
                snapshot = {
                    "provider": config.provider,
                    "model": config.model,
                    "region": config.region,
                    "workspace": config.workspace,
                    "endpoint": endpoint(config),
                    "request_parameters": {
                        "stream": False,
                        "response_format": {"type": "json_object"},
                        **(
                            {"enable_thinking": False}
                            if qwen
                            else {"thinking": {"type": "disabled"}}
                        ),
                    },
                }
        except provider_config.CredentialUnavailable:
            raise KnownFailure("LLM_CONFIGURATION_UNAVAILABLE") from None
        user = dict(context)
        prompt = user.pop("system_prompt")
        reply = ChatClient(snapshot, key).complete(
            [
                {"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False, allow_nan=False)},
            ]
        )
        if (
            not reply
            or not isinstance(reply.content, str)
            or reply.model not in (None, snapshot["model"])
            or key in reply.content
        ):
            raise RuntimeError("LLM outcome unknown")
        return reply.content


class CosyVoice:
    def __init__(self, adapter):
        self.adapter = adapter

    def synthesize(self, source_text, config):
        try:
            return self.adapter.synthesize(source_text, config)
        except TTSError as exc:
            if exc.uncertain:
                raise
            raise KnownFailure("TTS_" + exc.category.upper()) from None


def build_worker(
    engine, *, region, workspace, tts_config, recordings=None, audio=None, recognition=None
):
    prompt = os.environ.get("DIALOGUE_PROMPT_FILE")
    if not prompt or not Path(prompt).read_text(encoding="utf-8").strip():
        raise ValueError("Missing Dialogue system prompt")
    config = validate_config(tts_config)
    config.setdefault("region", region)
    config.setdefault("workspace", workspace)
    synth = DashScopeSynthesizer()
    synth.validate(config)
    recordings = recordings or RecordingStore()
    if recognition is None:
        tools = AudioTools()
        requirement = process_requirement(tools, region, workspace)
        recognition = QwenRecognition(DashScopeASR(recordings, recordings, tools), requirement)
    return DialogueWorker(
        engine,
        recordings,
        audio or AudioStore(),
        recognition,
        DialogueFollowup(engine),
        CosyVoice(synth),
        Path(prompt),
        config,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt_id", type=UUID)
    parser.add_argument("--region", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--config-json", required=True, help="非敏感 CosyVoice 配置 JSON")
    args = parser.parse_args()
    engine = create_database_engine()
    try:
        worker = build_worker(
            engine,
            region=args.region,
            workspace=args.workspace,
            tts_config=json.loads(args.config_json),
        )
        while worker.run_once(args.attempt_id):
            pass
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
