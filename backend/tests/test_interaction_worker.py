"""Formal scan tests using public recording/help APIs and offline suppliers."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, text
from sqlalchemy.orm import Session
from test_assessment_http import access, issue
from test_assessment_session import create
from test_dialogue_http import Api
from test_dialogue_store import Flow
from test_dialogue_worker import upload
from test_dialogue_worker import worker as dialogue_worker
from test_qa_http import wav
from test_speaking_guidance import CONTRACT, FakeGuidance, help_request
from test_speaking_process_asr import REQUIREMENT, FakeASR, ready, segment

from app.api.assessment_repetition import get_recording_store
from app.api.teacher_api import get_audio_store
from app.api.teacher_review import get_scoring_registry
from app.evaluation import provider_config
from app.main import app
from app.media.fixed_audio import AudioData
from app.sessions.assessment_session import (
    TEACHER_MANAGEMENT_SCOPE,
    AssessmentSession,
    ordered_tasks,
)
from app.sessions.submission import Playback
from app.task_types import speaking_asr_worker, speaking_guidance_worker
from app.task_types.dialogue import Step
from app.task_types.dialogue_models import DialogueOperation
from app.task_types.speaking_asr import SpeakingASR
from app.task_types.speaking_guidance import GuidanceAudio, SpeakingHelpRequest
from app.workers import interaction
from app.workers.interaction import IDLE_SECONDS, InteractionWorker

pytest_plugins = ("test_speaking_checkpoint_a",)
WORKBENCH_SCOPE = "local-qa-workbench-v1"


class FakeTTS:
    def __init__(self):
        self.calls = []

    def synthesize(self, source, config):
        self.calls.append((source, config))
        return AudioData(wav(), "audio/wav")


@pytest.fixture
def runtime(db, client, bank, tmp_path):
    flow = Flow(db, bank, tmp_path, 2)
    dialogue = Api(db, client, flow, scope=TEACHER_MANAGEMENT_SCOPE)
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    app.dependency_overrides[get_recording_store] = lambda: flow.upload[-1]
    logic = dialogue_worker(dialogue, tmp_path)
    logic.tts_config = {**logic.tts_config, "sample_rate": 16000}
    worker = InteractionWorker(
        logic, FakeASR(), REQUIREMENT, FakeGuidance(), logic.prompt_file, CONTRACT, FakeTTS()
    )
    return dialogue, worker


def test_dialogue_advances_without_ids_and_stops_at_final_round(db, runtime):
    api, worker = runtime
    other = Api(db, api.client, api.flow, scope=WORKBENCH_SCOPE)
    upload(other)
    upload(api)
    assert worker.run_once() == 1
    # A fresh worker instance uses only the committed checkpoint.
    restarted = replace(worker, dialogue=replace(worker.dialogue))
    assert restarted.run_once() == 1
    assert restarted.run_once() == 1
    assert restarted.run_once() == 0
    assert api.state()["dialogue"]["phase"] == "QUESTION_READY"
    upload(api)
    assert restarted.run_once() == 1
    assert restarted.run_once() == 0
    assert api.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    assert not api.state()["submission_exists"]
    assert other.state()["dialogue"]["phase"] == "PROCESSING_ASR"
    assert worker.dialogue.asr.calls == [Step.ASR, Step.ADVANCE, Step.TTS, Step.ASR]


def new_speaking(db, client, original_root, scope=TEACHER_MANAGEMENT_SCOPE):
    original = UUID(original_root.rsplit("/", 1)[1])
    with Session(db) as db_session, db_session.begin():
        owner = db_session.get(AssessmentSession, original)
        registry = app.dependency_overrides[get_scoring_registry]()
        store = app.dependency_overrides[get_audio_store]()
        sid = create(
            db_session,
            (owner.paper_id, None, None, None, registry, store),
            request=str(uuid4()),
            scope=scope,
        ).session_id
        task_id = ordered_tasks(db_session, sid)[0].session_task_id
    root = f"/assessment/sessions/{sid}"
    base = f"{root}/tasks/{task_id}"
    headers = access(issue(client, sid))
    result = client.post(base + "/attempt", headers=headers)
    assert result.status_code == 200
    return root, base, headers, result.json()["attempt_id"]


def request_help(client, base, headers, aid):
    result = help_request(client, base, headers, aid)
    assert result.status_code == 200, result.text
    return UUID(result.json()["help_request_id"])


@pytest.mark.parametrize(("asr_mode", "asr_status"), [("TEXT", "READY"), ("ERROR", "FAILED")])
def test_same_sweep_serves_all_types_and_does_not_deliver_audio(
    db, client, runtime, flow, asr_mode, asr_status
):
    dialogue, worker = runtime
    worker.asr.mode = asr_mode
    upload(dialogue)
    root, base, headers, aid = ready(client, flow)
    operation_id, _ = segment(client, root, base, headers, aid, "segment")
    other = ready(client, lambda _: new_speaking(db, client, root))
    help_id = request_help(client, *other[1:])
    assert worker.run_once() == 4
    with Session(db) as session:
        assert session.get(SpeakingASR, operation_id).status == asr_status
        help_row = session.get(SpeakingHelpRequest, help_id)
        assert help_row.status == "READY"
        assert help_row.prompt_sha256
        audio = session.scalar(
            select(GuidanceAudio).where(GuidanceAudio.help_request_id == help_id)
        )
        assert audio.status == "READY"
        assert (
            session.scalar(select(Playback).where(Playback.guidance_audio_id == audio.audio_id))
            is None
        )
    assert worker.asr.calls == 1
    assert len(worker.guidance.calls) == len(worker.tts.calls) == 1
    assert worker.dialogue.asr.calls == [Step.ASR]
    assert worker.run_once() == 1
    assert worker.asr.calls == 1
    assert len(worker.guidance.calls) == len(worker.tts.calls) == 1


def expire(db, rows):
    with Session(db) as session, session.begin():
        past = session.scalar(select(text("clock_timestamp() - interval '1 minute'")))
        for model, identity, dispatched in rows:
            job = session.get(model, identity)
            job.lease_until = past
            if dispatched:
                job.dispatched_at = past


def test_lease_recovery_is_scoped_and_never_resends_dispatch(db, client, runtime, flow):
    _, worker = runtime
    contexts = [ready(client, flow)]
    root = contexts[0][0]
    for scope in (TEACHER_MANAGEMENT_SCOPE, WORKBENCH_SCOPE, TEACHER_MANAGEMENT_SCOPE):
        contexts.append(ready(client, lambda _, scope=scope: new_speaking(db, client, root, scope)))
    asr_ids = [segment(client, *context, "record")[0] for context in contexts]
    for identity in asr_ids:
        assert speaking_asr_worker.claim(db, identity, REQUIREMENT)
    help_ctx = ready(client, lambda _: new_speaking(db, client, root, WORKBENCH_SCOPE))
    help_id = request_help(client, *help_ctx[1:])
    assert speaking_guidance_worker.claim(db, help_id, prompt="prompt", contract=CONTRACT)
    # Make the fourth Attempt obsolete while it has a claim.
    _, base, headers, aid = contexts[-1]
    response = client.post(
        base + "/redo", headers=headers, json={"expected_attempt_id": aid, "redo_request_id": "new"}
    )
    assert response.status_code == 200
    expire(
        db,
        [(SpeakingASR, identity, index > 0) for index, identity in enumerate(asr_ids)]
        + [(SpeakingHelpRequest, help_id, True)],
    )
    assert worker.run_once() == 3
    assert worker.run_once() == 0
    with Session(db) as session:
        assert [session.get(SpeakingASR, identity).status for identity in asr_ids] == [
            "READY",
            "UNKNOWN",
            "RUNNING",
            "RUNNING",
        ]
        assert session.get(SpeakingHelpRequest, help_id).status == "RUNNING"
    assert worker.asr.calls == 1 and worker.guidance.calls == []


def test_two_instances_skip_inflight_and_isolate_late_dialogue_result(db, runtime, monkeypatch):
    first, worker = runtime
    upload(first)
    entered, release = Event(), Event()
    recognize = worker.dialogue.asr.recognize

    def blocking(rec):
        entered.set()
        assert release.wait(timeout=10)
        return recognize(rec)

    monkeypatch.setattr(worker.dialogue.asr, "recognize", blocking)
    second_worker = replace(worker, dialogue=dialogue_worker(first, worker.guidance_prompt.parent))
    with ThreadPoolExecutor(1) as executor:
        pending = executor.submit(worker.run_once)
        try:
            assert entered.wait(timeout=10)
            assert second_worker.run_once() == 0
            second = Api(db, first.client, first.flow, scope=TEACHER_MANAGEMENT_SCOPE)
            upload(second)
            assert second_worker.run_once() == 1
            assert second.state()["dialogue"]["checkpoint"] == "B"
            new_attempt = first.redo()["attempt_id"]
        finally:
            release.set()
        assert pending.result(timeout=10) == 1
    assert first.state()["attempt_id"] == new_attempt
    assert first.state()["dialogue"]["checkpoint"] == "Q"
    with Session(db) as session:
        assert session.get(DialogueOperation, UUID(first.aid)).dispatched_at is not None
    assert worker.dialogue.asr.calls == second_worker.dialogue.asr.calls == [Step.ASR]


def test_saved_tts_recovers_and_interrupted_dispatch_stays_unknown(db, client, runtime, flow):
    _, worker = runtime
    main = ready(client, flow)
    other = ready(client, lambda _: new_speaking(db, client, main[0]))
    outside = ready(client, lambda _: new_speaking(db, client, main[0], WORKBENCH_SCOPE))
    help_ids = [request_help(client, *context[1:]) for context in (main, other, outside)]
    for help_id in help_ids:
        work = speaking_guidance_worker.claim(db, help_id, prompt="prompt", contract=CONTRACT)
        assert speaking_guidance_worker.execute(db, work, FakeGuidance())
    ref, digest = worker.dialogue.audio.put(wav())
    with Session(db) as session, session.begin():
        saved, sending, outside_audio = (
            session.scalar(select(GuidanceAudio).where(GuidanceAudio.help_request_id == help_id))
            for help_id in help_ids
        )
        saved.status, saved.storage_ref, saved.content_sha256, saved.media_type = (
            "SAVED",
            ref,
            digest,
            "audio/wav",
        )
        sending.status, sending.execution_id = "SENDING", uuid4()
        outside_audio.status, outside_audio.execution_id = "SENDING", uuid4()
        identities = (saved.audio_id, sending.audio_id, outside_audio.audio_id)
    assert worker.run_once() == 1
    assert worker.run_once() == 1
    assert worker.run_once() == 0
    with Session(db) as session:
        assert [session.get(GuidanceAudio, identity).status for identity in identities] == [
            "READY",
            "UNKNOWN",
            "SENDING",
        ]
    assert worker.tts.calls == []


def test_busy_tts_candidate_does_not_hide_next_page(db, client, runtime, flow, monkeypatch):
    _, worker = runtime
    original = ready(client, flow)
    other = ready(client, lambda _: new_speaking(db, client, original[0]))
    for index, context in enumerate((original, other)):
        help_id = request_help(client, *context[1:])
        work = speaking_guidance_worker.claim(db, help_id, prompt="prompt", contract=CONTRACT)
        provider = FakeGuidance({"guidance_text": f"引导 {index}"})
        assert speaking_guidance_worker.execute(db, work, provider)

    monkeypatch.setattr(interaction, "BATCH_SIZE", 1)
    entered, release = Event(), Event()
    synthesize = worker.tts.synthesize

    def blocked(source, config):
        entered.set()
        assert release.wait(timeout=10)
        return synthesize(source, config)

    monkeypatch.setattr(worker.tts, "synthesize", blocked)
    second = replace(worker, tts=FakeTTS())
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(worker.run_once)
        try:
            assert entered.wait(timeout=10)
            assert second.run_once() == 1
        finally:
            release.set()
        assert pending.result(timeout=10) == 1
    assert {source for source, _ in worker.tts.calls + second.tts.calls} == {"引导 0", "引导 1"}
    assert len(worker.tts.calls) == len(second.tts.calls) == 1
    assert second.run_once() == 0


def test_production_builder_checks_provider_and_shares_storage(db, tmp_path, monkeypatch):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("测试系统提示词", encoding="utf-8")
    settings = {
        "DASHSCOPE_API_KEY": "offline-test-only",
        "DASHSCOPE_REGION": "cn-beijing",
        "DASHSCOPE_WORKSPACE": "offline-test",
        "DIALOGUE_PROMPT_FILE": str(prompt),
        "SPEAKING_GUIDANCE_PROMPT_FILE": str(prompt),
        "SPEAKING_GUIDANCE_MODEL": "qwen-plus",
        "INTERACTION_TTS_CONFIG_JSON": json.dumps(
            {
                "provider": "dashscope",
                "model": "test-only",
                "voice": "test-only",
                "version": "cosyvoice-sdk-v2",
                "format": "wav",
                "sample_rate": 16000,
                "speed": 1,
            }
        ),
        "RECORDING_ROOT": str(tmp_path / "recordings"),
        "FIXED_AUDIO_ROOT": str(tmp_path / "audio"),
        "INTERACTION_DERIVED_AUDIO_ROOT": str(tmp_path / "derived"),
        "VNEXT_LLM_PROVIDER_ENCRYPTION_KEY": Fernet.generate_key().decode("ascii"),
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(interaction.ConfigurationError, match="Dialogue active LLM"):
        interaction.build_worker(db)
    with Session(db) as session, session.begin():
        provider_config.save(
            session, provider="deepseek", model="deepseek-flash", api_key="offline-llm-only"
        )
    worker = interaction.build_worker(db)
    assert worker.asr is worker.dialogue.asr.adapter
    assert (
        worker.dialogue.recordings.root == worker.asr.original_store.root == tmp_path / "recordings"
    )
    assert worker.asr.derived_store.root == tmp_path / "derived"
    assert worker.dialogue.audio.root == tmp_path / "audio"
    assert worker.run_once() == 0


def test_idle_wait_and_no_delay_after_progress(runtime, monkeypatch):
    _, worker = runtime
    scans = iter((1, 0))
    monkeypatch.setattr(worker, "run_once", lambda stop: next(scans))
    stop = Event()
    waits = []

    def wait(delay):
        waits.append(delay)
        stop.set()

    monkeypatch.setattr(stop, "wait", wait)
    worker.run(stop)
    assert waits == [IDLE_SECONDS]
