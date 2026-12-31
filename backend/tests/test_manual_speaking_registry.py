"""The local-only plugin freezes the real Speaking contracts at publication."""

import importlib.util
from dataclasses import asdict, replace
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_paper import draft
from test_publication import TEST_AUDIO_CONFIG
from test_taskbank import CONTENT, write

from app.evaluation import provider_config
from app.evaluation.speaking_text_contract import PROMPT_SHA256, PROMPT_VERSION
from app.evaluation.speaking_text_execution_contract import DEEPSEEK_ENDPOINT
from app.evaluation.worker import KnownFailure
from app.media.audio_inspection import AudioTools
from app.media.audio_normalization import AudioSpec
from app.papers.paper import EvaluationPlan, add_entry
from app.papers.publication import publish, select_plugin
from app.scoring.registry import PRODUCTION_REGISTRY

spec = importlib.util.spec_from_file_location(
    "manual_speaking_registry", Path(__file__).parent / "manual" / "speaking_registry.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_local_speaking_plan_publishes_real_contracts(db, bank):
    tools = AudioTools()
    audio = asdict(
        AudioSpec("wav", "pcm_s16le", 16000, 1, "1", tools.version(), tools.version(probe=True))
    )
    asr = {
        "provider": "dashscope",
        "model": "qwen3-asr-flash",
        "region": "cn-beijing",
        "workspace": "test-workspace",
        "enable_itn": True,
        "language": "zh",
        "audio_spec": audio,
        "processing_version": "1",
        "confirmed_no_text": False,
    }
    text = {
        "provider": "deepseek",
        "model": "deepseek-flash",
        "api_version": "deepseek-chat-json-v1",
        "endpoint": DEEPSEEK_ENDPOINT,
        "temperature": 1,
        "response_format": "json_object",
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": PROMPT_SHA256,
        "max_tokens": 1024,
        "thinking": "disabled",
    }
    registry = module.speaking_registry("test-version", asr, text)
    assert PRODUCTION_REGISTRY.resolve(module.SpeakingTestPlugin.plugin_id, "test-version") is None
    task = write(db, bank, replace(CONTENT, task_type="speaking"))
    paper_id = draft(db, bank)
    with Session(db) as session, session.begin():
        entry = add_entry(
            session, paper_id=paper_id, expected_version=0, task_id=task.task_id, position=1
        )
        select_plugin(
            session,
            paper_id=paper_id,
            expected_version=1,
            plugin_id=module.SpeakingTestPlugin.plugin_id,
            version="test-version",
            registry=registry,
        )
        publish(
            session,
            paper_id=paper_id,
            expected_version=2,
            registry=registry,
            audio_config=TEST_AUDIO_CONFIG,
        )
        plan = session.scalar(
            select(EvaluationPlan).where(EvaluationPlan.paper_entry_id == entry.paper_entry_id)
        )
        assert [r["source"] for r in plan.requirements] == [
            module.ASR_SOURCE,
            module.DEEPSEEK_SOURCE,
        ]
        assert plan.requirements[1]["depends_on"] == {
            "requirement_index": 0,
            "source": module.ASR_SOURCE,
            "version": "1",
        }
        assert plan.requirements[0]["parameters"] == asr
        assert plan.requirements[1]["parameters"] == text
    with pytest.raises(RuntimeError, match="does not calculate"):
        registry.resolve(module.SpeakingTestPlugin.plugin_id, "test-version").score_task(
            None, None, None
        )
    with pytest.raises(ValueError, match="Invalid Speaking"):
        module.speaking_registry("test-version", {**asr, "workspace": ""}, text)


def test_speaking_deepseek_uses_existing_configuration(db, monkeypatch):
    monkeypatch.setenv("VNEXT_LLM_PROVIDER_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with Session(db) as session, session.begin():
        saved = provider_config.save(
            session, provider="deepseek", model="deepseek-flash", api_key="fixture-only-key"
        )
        credential_id = saved.credential_id
    adapter = module.configured_deepseek_adapter(db, "deepseek-flash")
    assert adapter.key_provider() == "fixture-only-key"
    with pytest.raises(KnownFailure, match="LLM_CONTRACT_UNAVAILABLE"):
        module.configured_deepseek_adapter(db, "deepseek-v4-pro").key_provider()
    with Session(db) as session, session.begin():
        provider_config.disable(session, credential_id)
    with pytest.raises(KnownFailure, match="LLM_CREDENTIALS_MISSING"):
        adapter.key_provider()
