"""正式测评 HTTP 和真实 PostgreSQL 上的离线 Worker 集成测试。"""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_dialogue_http import GUIDE, QUESTION, Api
from test_publication import TEST_AUDIO_CONFIG
from test_qa_http import wav

from app.evaluation.worker import AdapterResult, KnownFailure
from app.media.fixed_audio import AudioData
from app.task_types.dialogue import UNKNOWN, Step
from app.task_types.dialogue_models import DialogueOperation, DialogueTurn
from app.task_types.dialogue_worker import DialogueWorker, _dispatch, claim, main

pytest_plugins = ("test_dialogue_http",)


class Offline:
    def __init__(self):
        self.calls = []
        self.contexts = []
        self.failures = {}
        self.payload = {"status": "TEXT", "text": "answer", "request_id": "trace"}

    def call(self, step):
        self.calls.append(step)
        if step in self.failures:
            raise self.failures[step]

    def recognize(self, recording):
        assert (
            recording["sha256"] == hashlib.sha256(wav()).hexdigest()
            and recording["media_type"] == "audio/wav"
        )
        self.call(Step.ASR)
        return AdapterResult(self.payload, provider="offline", model="test")

    def generate(self, context):
        self.contexts.append(context)
        self.call(Step.ADVANCE)
        return '{"next_question":"again?","should_end":true}'

    def synthesize(self, question, config):
        assert question == "again?"
        self.call(Step.TTS)
        return AudioData(wav(), "audio/wav")


def worker(a, tmp_path):
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("live", encoding="utf-8")
    provider = Offline()
    return DialogueWorker(
        a.db,
        a.flow.upload[-1],
        a.flow.audio,
        provider,
        provider,
        provider,
        prompt,
        TEST_AUDIO_CONFIG,
    )


def upload(a):
    state = a.state()
    a.turn = state["dialogue"]["turn_id"]
    if not state["guide_complete"]:
        a.finish(a.play("guide", "GUIDE"))
    a.finish(a.play(a.turn))
    recording = a.record(a.turn)
    assert a.upload(recording).status_code == 200
    return recording


def retry(a, code=200, **kw):
    op = a.state()["dialogue"]["operation"]
    return a.post(
        "/dialogue/retry",
        code,
        attempt_id=a.aid,
        turn_id=a.turn,
        step=op["step"],
        generation=op["generation"],
        **kw,
    )


def drain(w):
    while w.run_once():
        pass


@pytest.mark.parametrize("api", [1, 3], indirect=True)
def test_rounds(api, tmp_path):
    a = api
    w = worker(a, tmp_path)
    for i in range(a.flow.target):
        upload(a)
        assert a.state() == a.state()
        assert w.asr.calls == [Step.ASR, Step.ADVANCE, Step.TTS] * i
        drain(w)
        state = a.state()
        assert state["dialogue"]["completed_rounds"] == i + 1
        if i + 1 < a.flow.target:
            assert state["dialogue"]["phase"] == "QUESTION_READY"
            assert not state["initial_prompt_complete"]
            assert state["allowed_actions"] == ["START_INITIAL_PROMPT", "REDO_ATTEMPT"]
            assert w.asr.contexts[-1]["system_prompt"] == (str(i) if i else "live")
            w.prompt_file.write_text(str(i + 1))
    assert w.asr.calls == [Step.ASR, Step.ADVANCE, Step.TTS] * (a.flow.target - 1) + [Step.ASR]
    assert state["dialogue"]["phase"] == "READY_TO_FINISH"
    assert state["allowed_actions"] == ["FINISH_DIALOGUE", "REDO_ATTEMPT"]
    assert not state["submission_exists"]
    if a.flow.target == 3:
        assert [item["question"] for item in w.asr.contexts[-1]["history"]] == [QUESTION, "again?"]


def test_guide_silence_and_evidence(guided, tmp_path):
    a = guided
    w = worker(a, tmp_path)
    w.asr.payload = {
        "status": "NO_TEXT",
        "text": None,
        "reason": "no_speech",
        "confirmed_no_speech": True,
        "request_id": "trace",
    }
    r = upload(a)
    drain(w)
    (ctx,) = w.asr.contexts
    assert GUIDE not in str(ctx)
    assert ctx == {
        "history": [{"question": QUESTION, "asr_text": None, "no_recognized_speech": True}],
        "ai_followup_scope": "scope",
        "system_prompt": "live",
    }
    with Session(a.db) as s:
        turn = s.get(DialogueTurn, UUID(a.turn))
        assert turn.semantic == "NO_RECOGNIZED_SPEECH" and turn.reason == "no_speech"
        assert turn.evidence_id and turn.asr_evidence["result"]["payload"] == w.asr.payload
        assert turn.asr_evidence["recording_id"] == r["recording_id"]
    assert a.state()["guide_complete"]
    assert "trace" not in str(a.state())
    upload(a)
    drain(w)
    assert a.state()["dialogue"]["phase"] == "READY_TO_FINISH"


@pytest.mark.parametrize("step", [Step.ASR, Step.ADVANCE, Step.TTS])
def test_retry_budget(api, tmp_path, monkeypatch, step):
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "1")
    a = api
    w = worker(a, tmp_path)
    w.asr.failures[step] = KnownFailure("NETWORK")
    first = a.play("first")
    a.finish(first, False)
    assert a.state()["dialogue"]["phase"] == "RECOVERABLE_ERROR"
    a.finish(a.play("recover", "TECHNICAL_RETRY", retry_of_id=first["playback_id"]))
    assert a.upload(a.record()).status_code == 200
    drain(w)
    assert w.asr.calls.count(step) == 2
    assert w.asr.calls.count(Step.ADVANCE) == (
        0 if step == Step.ASR else 2 if step == Step.ADVANCE else 1
    )
    before = a.state()
    assert before["dialogue"]["error"] == "STEP_FAILED"
    assert before == a.state() and not w.run_once()
    a.turn = before["dialogue"]["turn_id"]
    if step == Step.TTS:
        assert before["dialogue"]["question"] == "again?"
    retry(a)
    assert w.run_once()
    with Session(a.db) as s:
        op = s.get(DialogueOperation, UUID(a.aid))
        assert op.retries_left == 0 and not op.error
    assert a.state() == a.state()
    assert w.run_once()
    assert not w.run_once()
    assert w.asr.calls.count(step) == 4
    w.asr.failures.clear()
    retry(a)
    drain(w)
    assert a.state()["dialogue"]["phase"] == "QUESTION_READY"
    assert w.asr.calls.count(step) == 5
    if step == Step.TTS:
        assert w.asr.calls.count(Step.ADVANCE) == 1
        assert a.state()["dialogue"]["turn_id"] == a.turn


@pytest.mark.parametrize("step", [Step.ASR, Step.ADVANCE, Step.TTS])
def test_unknown_requires_acknowledgment(api, tmp_path, monkeypatch, step):
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "2")
    a = api
    w = worker(a, tmp_path)
    w.asr.failures[step] = TimeoutError("private")
    upload(a)
    drain(w)
    state = a.state()
    assert state["dialogue"]["error"] == UNKNOWN and "private" not in str(state)
    a.turn = state["dialogue"]["turn_id"]
    retry(a, 409)
    retry(a, 409, accept_unknown=False)
    assert not w.run_once() and w.asr.calls.count(step) == 1
    retry(a, accept_unknown=True)
    w.asr.failures.clear()
    drain(w)
    assert a.state()["dialogue"]["phase"] == "QUESTION_READY"


def expire(a):
    with a.db.begin() as c:
        c.execute(
            text(
                "UPDATE dialogue_operations SET lease_until=clock_timestamp()-interval '1 second' WHERE attempt_id=:aid"
            ),
            {"aid": UUID(a.aid)},
        )


def test_claim_and_interruptions(api, tmp_path):
    a = api
    upload(a)
    w = worker(a, tmp_path)
    barrier = Barrier(2)

    def compete(_):
        barrier.wait(timeout=10)
        return claim(a.db)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(compete, [1, 2]))
    assert results.count(None) == 1
    stale = next(x for x in results if x)
    expire(a)
    fresh = claim(a.db)
    assert fresh.operation == stale.operation and fresh.token != stale.token
    assert not w.execute(stale)
    assert _dispatch(a.db, fresh)
    assert not _dispatch(a.db, fresh)
    expire(a)
    assert not w.run_once() and not w.asr.calls
    assert a.state()["dialogue"]["error"] == UNKNOWN
    retry(a, accept_unknown=True)
    work = claim(a.db)
    assert work.operation.generation > stale.operation.generation
    assert w.execute(work)
    assert not w.execute(work)
    assert w.asr.calls == [Step.ASR]


def test_expired_result_after_new_generation(api, tmp_path):
    a = api
    upload(a)
    w = worker(a, tmp_path)
    recognize = w.asr.recognize

    def late(*args):
        expire(a)
        assert not w.run_once()
        retry(a, accept_unknown=True)
        return recognize(*args)

    w.asr.recognize = late
    assert not w.run_once()
    with Session(a.db) as db:
        assert db.get(DialogueTurn, UUID(a.turn)).evidence_id is None
    w.asr.recognize = recognize
    assert w.run_once()
    assert w.asr.calls == [Step.ASR, Step.ASR]


def test_redo_during_provider_call(api, tmp_path):
    a = api
    upload(a)
    w = worker(a, tmp_path)
    sent = Event()
    release = Event()
    recognize = w.asr.recognize

    def slow(*args):
        sent.set()
        assert release.wait(10)
        return recognize(*args)

    w.asr.recognize = slow
    with ThreadPoolExecutor() as pool:
        result = pool.submit(w.run_once)
        try:
            assert sent.wait(10)
            assert not w.run_once()
            fresh = a.redo()
        finally:
            release.set()
        assert not result.result()
    assert a.state()["attempt_id"] == fresh["attempt_id"]
    assert not w.run_once()
    with Session(a.db) as s:
        assert s.get(DialogueTurn, UUID(a.turn)).evidence_id is None


def test_corrupt_input_and_unconfirmed_silence(api, tmp_path):
    a = api
    w = worker(a, tmp_path)
    upload(a)
    info, resource, store = a.flow.upload
    path = store.path(resource.storage_ref, info.sha256)
    path.write_bytes(b"bad")
    assert w.run_once() and not w.asr.calls
    assert a.state()["dialogue"]["checkpoint"] == "A"
    path.write_bytes(wav())
    retry(a)
    w.asr.payload = {"status": "NO_TEXT", "text": None, "reason": "timeout"}
    assert w.run_once()
    assert a.state()["dialogue"]["checkpoint"] == "A"
    assert not w.run_once()


@pytest.mark.db_isolated
def test_preserve_evidence(api, tmp_path):
    upload(api)
    w = worker(api, tmp_path)
    assert w.run_once()
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with api.db.connect() as c:
        config.attributes["connection"] = c
        with pytest.raises(DBAPIError, match="cannot discard dialogue execution or evidence"):
            command.downgrade(config, "0031_dialogue_guide")
        c.rollback()
        assert c.scalar(
            select(DialogueTurn.evidence_id).where(DialogueTurn.turn_id == UUID(api.turn))
        )


def test_offline_entrypoint(api, tmp_path, monkeypatch):
    a = api
    upload(a)
    (tmp_path / "prompt.txt").write_text("live")
    (tmp_path / "question.json").write_text('{"next_question":"again?"}')
    (tmp_path / "question.wav").write_bytes(wav())
    (tmp_path / "asr.json").write_text('{"status":"TEXT","text":"answer"}')
    monkeypatch.setattr("sys.argv", ["dialogue_worker", a.aid, "--offline-dir", str(tmp_path)])
    monkeypatch.setenv("RECORDING_ROOT", str(a.flow.upload[-1].root))
    monkeypatch.setenv("FIXED_AUDIO_ROOT", str(a.flow.audio.root))
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+psycopg://localhost/production")
    monkeypatch.setattr("app.task_types.dialogue_worker.create_engine", lambda url: a.db)
    with pytest.raises(SystemExit, match="2"):
        main()
    monkeypatch.setenv("TEST_DATABASE_URL", "postgresql+psycopg://localhost/test_dialogue")
    main()
    state = a.state()["dialogue"]
    assert state["phase"] == "QUESTION_READY" and state["question"] == "again?"


@pytest.mark.parametrize("api", [1], indirect=True)
@pytest.mark.parametrize("sent", [False, True])
def test_unrestorable_candidate(api, tmp_path, monkeypatch, sent):
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "2")
    bad, good = sorted([api, Api(api.db, api.client, api.flow)], key=lambda a: a.aid)
    upload(bad)
    upload(good)
    w = worker(good, tmp_path)
    if sent:
        work = claim(api.db, UUID(bad.aid))
        assert _dispatch(api.db, work)
        expire(bad)
    with Session(api.db) as db, db.begin():
        db.get(DialogueOperation, UUID(bad.aid)).step = Step.TTS
    assert bad.state()["dialogue"]["error"] == "DIALOGUE_FACTS_UNAVAILABLE"
    assert w.run_once()
    assert good.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    assert not w.run_once()
    assert not w.run_once(UUID(bad.aid))
    assert w.asr.calls == [Step.ASR]
    with Session(api.db) as db:
        op = db.get(DialogueOperation, UUID(bad.aid))
        assert op.step == Step.TTS and op.retries_left == 2 and op.error is None
        assert op.claim_token == (work.token if sent else None)
        assert (op.dispatched_at is not None) == sent
        assert db.get(DialogueTurn, UUID(bad.turn)).evidence_id is None
    assert bad.redo()["attempt_id"] != bad.aid


def test_per_response_confirmation(api, tmp_path):
    w = worker(api, tmp_path)
    upload(api)
    w.asr.payload = {
        "status": "NO_TEXT",
        "text": "",
        "confirmed_no_speech": True,
        "reason": "silence",
    }
    drain(w)
    with Session(api.db) as db:
        first = db.get(DialogueTurn, UUID(api.turn))
        assert first.transcript == "" and first.asr_evidence["result"]["payload"] == w.asr.payload
    upload(api)
    w.asr.payload = {"status": "NO_TEXT", "text": "", "reason": "unverified"}
    assert w.run_once()
    assert api.state()["dialogue"]["checkpoint"] == "A"
    retry(api)
    w.asr.failures[Step.ASR] = KnownFailure("NETWORK")
    assert w.run_once()
    assert api.state()["dialogue"]["checkpoint"] == "A"
    retry(api)
    w.asr.failures.clear()
    w.asr.payload = {"status": "TEXT", "text": "answer"}
    assert w.run_once()
    assert api.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    with Session(api.db) as db:
        assert db.get(DialogueTurn, UUID(api.turn)).transcript == "answer"


def test_database_failure_propagates(api, monkeypatch):
    upload(api)

    def failed_load(self):
        raise DBAPIError(None, None, RuntimeError("database unavailable"))

    monkeypatch.setattr("app.task_types.dialogue_store.DialogueStore.load", failed_load)
    with pytest.raises(DBAPIError, match="database unavailable"):
        claim(api.db)
