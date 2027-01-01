"""Scoped orchestration across formal evaluation and settlement workers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import timedelta
from threading import Event
from uuid import UUID, uuid4

import pytest
from audio_helpers import wav_spec
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_assessment_session import create
from test_evaluation_worker import FakeAdapter, reg
from test_publication import TestPlugin
from test_score_settlement import prepare as prepare_closed
from test_speaking_acoustic import params as acoustic_params
from test_speaking_evaluation_input import OfflineAdapter, make_case, valid_consumption
from test_speaking_qwen_worker import Provider
from test_submission import deliver, submit

from app.evaluation import speaking_acoustic_contract, speaking_qwen_worker, worker
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.speaking_asr_models import SpeakingFormalASRAttempt, SpeakingFormalASROperation
from app.evaluation.speaking_text_execution_contract import DEEPSEEK_SOURCE, QWEN_SOURCE
from app.media.audio_inspection import AudioTools
from app.media.fixed_audio import AudioStore
from app.scoring.models import FinalScoreResult
from app.scoring.registry import SPEAKING_QWEN_ASR_CONTRACT, EvaluationContract, Registry
from app.sessions.assessment_session import (
    TEACHER_MANAGEMENT_SCOPE,
    AssessmentSession,
    ordered_tasks,
    redo_attempt,
    start_attempt,
)
from app.sessions.submission import EvaluationIntent
from app.workers import background

pytest_plugins = ("test_submission", "test_speaking_checkpoint_a", "test_close_manifest")
WORKBENCH = "local-qa-workbench-v1"
SCOPE = TEACHER_MANAGEMENT_SCOPE


def submitted(db, context, tmp_path, scope, *, choice="A"):
    with Session(db) as session, session.begin():
        paper = session.get(AssessmentSession, context["session_id"]).paper_id
        test_plugin = TestPlugin()
        test_plugin.evaluation_requirements["instruction"] = (
            {"source": "fake", "version": "1", "parameters": {}},
        )
        plugin = Registry(
            [test_plugin],
            [EvaluationContract("fake", "1", frozenset({"instruction"}), lambda p: p == {})],
        )
        owner = create(
            session,
            (paper, None, None, None, plugin, AudioStore(tmp_path)),
            request=str(uuid4()),
            scope=scope,
        )
        task = ordered_tasks(session, owner.session_id)[0]
        args = {"session_id": owner.session_id, "session_task_id": task.session_task_id}
        aid = start_attempt(session, **args).attempt_id
    args["attempt_id"] = aid
    deliver(db, args)
    with Session(db) as session, session.begin():
        return submit(session, args, choice=choice).submission_id, args


def jobs_for(db, sid):
    with Session(db) as session:
        return session.scalars(
            select(EvaluationJob).where(EvaluationJob.submission_id == sid)
        ).all()


def generic_runtime(db, adapter):
    return replace(
        background.build_evaluation_worker(db), registry=reg(), adapters={("fake", "1"): adapter}
    )


def test_scope_applies_to_intent_scheduling_claim_and_recovery(db, context, tmp_path):
    official, _ = submitted(db, context, tmp_path, SCOPE)
    outside, _ = submitted(db, context, tmp_path, WORKBENCH)
    adapter = FakeAdapter()
    runtime = generic_runtime(db, adapter)
    assert runtime.run_once()
    assert adapter.calls == 1 and jobs_for(db, official)[0].status == "READY"
    assert not jobs_for(db, outside)
    with Session(db) as session, session.begin():
        assert (
            session.scalar(
                select(EvaluationIntent).where(EvaluationIntent.submission_id == outside)
            ).scheduled_at
            is None
        )
        assert worker.schedule(session) == 1  # Existing explicit workbench invocation.
    job = jobs_for(db, outside)[0]
    args = {"registry": runtime.registry, "adapters": runtime.adapters, "lease": background.LEASE}
    assert worker.claim_job(db, job.job_id, **args, scope=SCOPE) is None
    assert worker.claim_job(db, job.job_id, **args)
    with Session(db) as session, session.begin():
        session.get(EvaluationJob, job.job_id).lease_until = session.scalar(
            select(func.clock_timestamp())
        ) - timedelta(seconds=1)
    assert not runtime.run_once()
    assert jobs_for(db, outside)[0].status == "RUNNING" and adapter.calls == 1


def test_invalid_intents_do_not_fill_automatic_schedule_batch(
    db, context, tmp_path, monkeypatch, caplog
):
    submission, _ = submitted(db, context, tmp_path, SCOPE)
    invalid_ids = [UUID(int=1), UUID(int=2)]
    with Session(db) as session, session.begin():
        valid = session.scalar(
            select(EvaluationIntent).where(EvaluationIntent.submission_id == submission)
        )
        for index, identity in enumerate(invalid_ids, start=1):
            session.add(
                EvaluationIntent(
                    intent_id=identity,
                    submission_id=submission,
                    paper_entry_id=valid.paper_entry_id,
                    requirement_index=index,
                )
            )

    monkeypatch.setattr(background, "BATCH_SIZE", 2)
    adapter = FakeAdapter()
    runtime = generic_runtime(db, adapter)
    assert runtime.run_once()
    assert jobs_for(db, submission)[0].status == "READY"
    assert adapter.calls == 1
    assert not runtime.run_once()

    later_submission, _ = submitted(db, context, tmp_path, SCOPE)
    assert runtime.run_once()
    assert jobs_for(db, later_submission)[0].status == "READY"
    assert not runtime.run_once() and adapter.calls == 2
    with Session(db) as session:
        assert session.scalar(select(func.count()).select_from(EvaluationJob)) == 2
        assert session.scalar(select(func.count()).select_from(RawEvaluation)) == 2
        assert session.scalars(
            select(EvaluationIntent.scheduled_at).where(EvaluationIntent.intent_id.in_(invalid_ids))
        ).all() == [None, None]
    assert all(f"intent={identity}" in caplog.text for identity in invalid_ids)
    assert "does not match its frozen plan" in caplog.text


def test_restarts_use_dispatch_boundary_and_explicit_unknown_retry(db, context, tmp_path):
    before, _ = submitted(db, context, tmp_path, SCOPE)
    after, _ = submitted(db, context, tmp_path, SCOPE)
    crash = FakeAdapter("crash")
    runtime = generic_runtime(db, crash)
    with Session(db) as session, session.begin():
        assert worker.schedule(session, scope=SCOPE) == 2
    before_job, after_job = jobs_for(db, before)[0].job_id, jobs_for(db, after)[0].job_id
    args = {
        "registry": runtime.registry,
        "adapters": runtime.adapters,
        "lease": background.LEASE,
        "scope": SCOPE,
    }
    assert worker.claim_job(db, before_job, **args)
    with pytest.raises(SystemExit, match="simulated process interruption"):
        worker.execute_claim(db, worker.claim_job(db, after_job, **args))
    with Session(db) as session, session.begin():
        expired = session.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
        session.get(EvaluationJob, before_job).lease_until = expired
        session.get(EvaluationJob, after_job).lease_until = expired
    offline = FakeAdapter()
    restarted = generic_runtime(db, offline)
    assert restarted.run_once()
    assert offline.calls == 1 and jobs_for(db, before)[0].status == "READY"
    assert jobs_for(db, after)[0].status == "UNKNOWN"
    assert not restarted.run_once() and offline.calls == 1
    with pytest.raises(ValueError, match="explicit acknowledgment"), Session(db) as s, s.begin():
        worker.authorize_retry(s, after_job)
    with Session(db) as s, s.begin():
        worker.authorize_retry(s, after_job, accept_unknown=True)
    assert restarted.run_once() and offline.calls == 2


def test_other_instance_advances_and_redo_isolates_inflight_result(db, context, tmp_path):
    first_id, task = submitted(db, context, tmp_path, SCOPE)
    adapter = FakeAdapter()
    entered, release = Event(), Event()
    runtime = generic_runtime(db, adapter)
    contender = generic_runtime(db, FakeAdapter())
    evaluate = adapter.evaluate

    def blocked(inputs, requirement):
        entered.set()
        assert release.wait(timeout=10)
        return evaluate(inputs, requirement)

    adapter.evaluate = blocked
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(runtime.run_once)
        try:
            assert entered.wait(timeout=10)
            assert not contender.run_once()
            other_id, _ = submitted(db, context, tmp_path, SCOPE)
            assert contender.run_once() and jobs_for(db, other_id)[0].status == "READY"
            with Session(db) as session, session.begin():
                current = redo_attempt(
                    session,
                    session_id=task["session_id"],
                    session_task_id=task["session_task_id"],
                    expected_attempt_id=task["attempt_id"],
                    redo_request_id="new",
                ).attempt_id
        finally:
            release.set()
        assert pending.result(timeout=10)
    assert adapter.calls == contender.adapters[("fake", "1")].calls == 1
    replacement = {**task, "attempt_id": current}
    deliver(db, replacement)
    with Session(db) as session, session.begin():
        replacement_id = submit(session, replacement, request="replacement").submission_id
        assert session.scalar(select(RawEvaluation).where(RawEvaluation.submission_id == first_id))
        assert not session.scalar(
            select(RawEvaluation).where(RawEvaluation.submission_id == replacement_id)
        )
    assert contender.run_once()
    assert jobs_for(db, replacement_id)[0].job_id != jobs_for(db, first_id)[0].job_id


@pytest.fixture
def speaking_routes(db, client, flow, monkeypatch, tmp_path):
    tools = AudioTools()
    spec = wav_spec(tools, "1", 16000)
    requirement = {
        "source": background.ASR[0],
        "version": background.ASR[1],
        "parameters": {
            "provider": "dashscope",
            "model": "qwen3-asr-flash",
            "region": "cn-beijing",
            "workspace": "test-workspace",
            "enable_itn": False,
            "language": "zh",
            "audio_spec": asdict(spec),
            "processing_version": "1",
            "confirmed_no_text": False,
        },
    }
    acoustic = {
        "source": background.ACOUSTIC[0],
        "version": background.ACOUSTIC[1],
        "parameters": acoustic_params(tools),
    }
    offline = {"source": "offline-speaking", "version": "1", "parameters": {}}
    contracts = [
        SPEAKING_QWEN_ASR_CONTRACT,
        EvaluationContract(
            *background.ACOUSTIC,
            frozenset({"speaking"}),
            speaking_acoustic_contract.valid_parameters,
            speaking_consumption_validator=speaking_acoustic_contract.valid_consumption,
        ),
        EvaluationContract(
            "offline-speaking",
            "1",
            frozenset({"speaking"}),
            lambda p: p == {},
            speaking_consumption_validator=valid_consumption,
        ),
    ]
    case = make_case(db, client, flow, monkeypatch, 2, [requirement, acoustic, offline], contracts)
    _, _, _, _, submission, registry, store, ids = case
    provider = Provider()
    adapter = OfflineAdapter()
    runtime = background.EvaluationWorker(
        db,
        {("offline-speaking", "1"): adapter},
        provider,
        store,
        background.RecordingStore(tmp_path / "derived"),
        tools,
        registry,
    )
    return runtime, provider, submission, ids


def test_speaking_routes_have_separate_batches(db, speaking_routes, monkeypatch):
    runtime, provider, submission, _ = speaking_routes
    monkeypatch.setattr(background, "BATCH_SIZE", 1)
    assert runtime.run_once()
    assert provider.calls == 2
    assert {job.status for job in jobs_for(db, submission)} == {"READY"}
    assert not runtime.run_once() and provider.calls == 2


def test_specialized_expired_dispatch_survives_restart(db, speaking_routes):
    runtime, provider, _, ids = speaking_routes
    job_id = ids[0]
    assert speaking_qwen_worker.prepare(
        db, job_id, runtime.recordings, runtime.derived, runtime.tools
    )
    operation, token = speaking_qwen_worker.claim(db, job_id, lease=background.LEASE)
    with Session(db) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        session.get(SpeakingFormalASRAttempt, token).dispatch_started_at = now
        session.get(SpeakingFormalASROperation, operation).lease_until = now - timedelta(seconds=1)
    assert replace(runtime).run_once()
    assert provider.calls == 0
    with Session(db) as session, session.begin():
        assert session.get(EvaluationJob, job_id).status == "UNKNOWN"
        with pytest.raises(ValueError, match="authorization"):
            speaking_qwen_worker.authorize_retry(session, operation)
        speaking_qwen_worker.authorize_retry(session, operation, accept_unknown=True)
    assert replace(runtime).run_once()
    assert provider.calls == 2 and not runtime.run_once()


def test_stop_keeps_saved_segment_and_does_not_start_next_call(speaking_routes):
    runtime, provider, _, _ = speaking_routes
    stop = Event()
    recognize = provider.recognize

    def recognize_then_stop(data, params):
        result = recognize(data, params)
        stop.set()
        return result

    provider.recognize = recognize_then_stop
    assert runtime.run_once(should_stop=stop.is_set)
    assert provider.calls == 1
    provider.recognize = recognize
    assert replace(runtime).run_once()
    assert provider.calls == 2 and not runtime.run_once()


def test_builder_assembles_only_existing_production_adapters(db):
    runtime = background.build_evaluation_worker(db)
    assert set(runtime.adapters) == {
        ("dashscope-qwen3-asr", "1"),
        ("qa-text-evaluation", "1"),
        ("dialogue-text-evaluation", "1"),
        ("local-dialogue-acoustic", "1"),
        ("local-qa-acoustic", "1"),
        ("iflytek-ise", "1"),
        (QWEN_SOURCE, "1"),
        (DEEPSEEK_SOURCE, "1"),
    }
    assert not runtime.run_once()


def test_settlement_skips_other_scopes_and_pending_does_not_count_as_progress(
    db, two_tasks, tmp_path
):
    pending, _, _, registry = prepare_closed(
        db, two_tasks, tmp_path, {"version": "v1", "default_ratio": 1}, scope=SCOPE
    )
    policy = {"version": "v1", "default_ratio": 0}
    finished, _, _, _ = prepare_closed(db, two_tasks, tmp_path, policy, scope=SCOPE)
    outside, _, _, _ = prepare_closed(db, two_tasks, tmp_path, policy, scope=WORKBENCH)
    assert not background.build_evaluation_worker(db).run_once()
    assert background.settlement_once(db, registry=registry)
    assert not background.settlement_once(db, registry=registry)
    with Session(db) as session:
        assert session.get(AssessmentSession, pending).status == "INPUT_CLOSED"
        assert session.get(AssessmentSession, outside).status == "INPUT_CLOSED"
        assert session.scalars(select(FinalScoreResult.session_id)).all() == [finished]
        assert session.scalars(select(EvaluationJob)).all() == []


def test_idle_and_database_backoff_are_interruptible(monkeypatch):
    from sqlalchemy.exc import OperationalError

    stop = Event()
    waits = []
    scans = iter((True, False, OperationalError(None, None, Exception("private")), False))

    def poll():
        result = next(scans)
        if isinstance(result, OperationalError):
            raise result
        return result

    def wait(delay):
        waits.append(delay)
        if len(waits) == 3:
            stop.set()

    monkeypatch.setattr(stop, "wait", wait)
    background.run(poll, stop)
    assert waits == [
        background.IDLE_SECONDS,
        background.DATABASE_BACKOFF_SECONDS,
        background.IDLE_SECONDS,
    ]
