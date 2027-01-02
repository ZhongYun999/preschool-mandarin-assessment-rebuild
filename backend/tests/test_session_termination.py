"""Termination serializes with child writes and provider dispatch."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import Response
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_assessment_http import access, create_body, issue
from test_background_worker import SCOPE, generic_runtime, jobs_for, submitted
from test_dialogue_worker import upload as upload_dialogue
from test_evaluation_worker import FakeAdapter
from test_interaction_worker import new_speaking, request_help
from test_repetition_http import start_ready, start_rec, upload
from test_speaking_process_asr import REQUIREMENT, ready, segment
from test_submission import deliver, submit
from test_teacher_api import AUTH

from app.api import assessment_operations, assessment_repetition, assessment_session
from app.evaluation import speaking_qwen_worker, worker
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.speaking_asr_models import SpeakingFormalASRAttempt
from app.media.fixed_audio import AudioStore
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.scoring.models import FinalScoreResult
from app.scoring.settlement import settle_session
from app.sessions.assessment_session import (
    AssessmentSession,
    SessionTask,
    ordered_tasks,
    start_attempt,
)
from app.sessions.close_manifest import CloseManifest, SettlementIntent
from app.sessions.credentials import SessionCredential
from app.sessions.submission import EvaluationIntent, Submission
from app.task_types import dialogue_worker, speaking_asr_worker, speaking_guidance_worker
from app.workers import background, interaction

pytest_plugins = (
    "test_assessment_http",
    "test_repetition_http",
    "test_background_worker",
    "test_interaction_worker",
)


def terminate(client, sid, **values):
    return client.post(f"/teacher/sessions/{sid}/terminate", headers=AUTH, json=values)


def create_formal(db, client, setup_api):
    body = create_body(db, setup_api["paper_id"])
    response = client.post("/teacher/assessment/sessions", headers=AUTH, json=body)
    assert response.status_code == 200, response.text
    return UUID(response.json()["session_id"]), body


@pytest.mark.db_isolated
def test_termination_is_terminal_idempotent_and_retains_history(
    db, client, setup_api, two_tasks, tmp_path
):
    sid, body = create_formal(db, client, setup_api)
    root = f"/assessment/sessions/{sid}"
    first, second = (access(issue(client, sid)) for _ in range(2))
    task = client.get(root, headers=first).json()["tasks"][0]
    attempt = client.post(f"{root}/tasks/{task['session_task_id']}/attempt", headers=first).json()
    assert client.post(f"/teacher/sessions/{sid}/terminate", headers=second).status_code == 401
    assert (
        client.post(
            f"/teacher/sessions/{sid}/terminate", headers={"Cookie": AUTH["Cookie"]}
        ).status_code
        == 403
    )
    assert terminate(client, two_tasks[0]["session_id"]).status_code == 404

    with pytest.raises(DBAPIError, match="ck_session_invalidation"), db.begin() as connection:
        connection.execute(
            text("UPDATE assessment_sessions SET status='TERMINATED' WHERE session_id=:sid"),
            {"sid": sid},
        )

    response = terminate(client, sid, reason="test reason")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["status"] == "TERMINATED" and data["invalid_reason"] == "test reason"
    assert data["invalidated_at"] and data["invalidated_by"]
    assert terminate(client, sid, reason="do not overwrite").json() == data
    for headers in (first, second):
        assert client.get(root, headers=headers).status_code == 401
        assert (
            client.post(
                root + "/close", headers=headers, json={"close_request_id": "too-late"}
            ).status_code
            == 401
        )
    assert (
        client.post(f"/teacher/assessment/sessions/{sid}/access-token", headers=AUTH).status_code
        == 409
    )

    result = client.get(f"/teacher/sessions/{sid}/result", headers=AUTH).json()
    assert result["status"] == result["progress"] == "TERMINATED"
    assert (
        not result["ready"]
        and result["manifest_id"] is None
        and result["final_total_score"] is None
    )
    assert (
        client.get(f"/teacher/sessions/{sid}/scoring", headers=AUTH).json()["progress"]
        == "TERMINATED"
    )
    assert client.get("/teacher/sessions", headers=AUTH, params={"status": "TERMINATED"}).json()[
        "items"
    ][0]["session_id"] == str(sid)
    assert (
        client.get(f"/teacher/participants/{body['participant_id']}/sessions", headers=AUTH).json()[
            "items"
        ][0]["progress"]
        == "TERMINATED"
    )
    overview = client.get(
        "/teacher/sessions/statistics", headers=AUTH, params={"status": "TERMINATED"}
    ).json()["overview"]
    assert (
        overview["progress_counts"]["TERMINATED"] == 1 and overview["finalized_session_count"] == 0
    )

    repeated = client.post("/teacher/assessment/sessions", headers=AUTH, json=body).json()
    assert repeated["session_id"] == str(sid) and repeated["status"] == "TERMINATED"
    new = client.post(
        "/teacher/assessment/sessions", headers=AUTH, json={**body, "create_request_id": "new"}
    ).json()
    assert new["session_id"] != str(sid) and new["status"] == "IN_PROGRESS"
    with Session(db) as session:
        assert session.get(SessionTask, UUID(task["session_task_id"])).current_attempt_id == UUID(
            attempt["attempt_id"]
        )
        credentials = session.scalars(
            select(SessionCredential).where(SessionCredential.session_id == sid)
        ).all()
        assert len(credentials) == 2
        assert all(
            row.revoked_at == session.get(AssessmentSession, sid).invalidated_at
            for row in credentials
        )
    for change in ("status='IN_PROGRESS'", "invalid_reason='overwritten'"):
        with (
            pytest.raises(DBAPIError, match="terminated session is immutable"),
            db.begin() as connection,
        ):
            connection.execute(
                text(f"UPDATE assessment_sessions SET {change} WHERE session_id=:sid"), {"sid": sid}
            )
    with pytest.raises(DBAPIError, match="session input is closed"), db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO close_manifests (manifest_id, session_id, close_request_id) VALUES (:id, :sid, 'late')"
            ),
            {"id": uuid4(), "sid": sid},
        )
    # Verify the projection separately from the revoked child credentials.
    with Session(db) as session:
        view = assessment_session.session_state(
            sid,
            Response(),
            authorized=sid,
            db=session,
            store=AudioStore(tmp_path),
            recording_store=RecordingStore(tmp_path),
        )
        assert view.status == "TERMINATED" and not view.input_closed
        assert not view.final_result_available and not view.allowed_actions
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with db.connect() as connection:
        config.attributes["connection"] = connection
        with pytest.raises(DBAPIError, match="termination and invalidation must be preserved"):
            command.downgrade(config, "0033_participants")
        connection.rollback()


@pytest.mark.parametrize("operation", ["close", "submit", "redo", "recording"])
@pytest.mark.parametrize("first", ["write", "terminate"])
def test_termination_serializes_with_child_writes(
    db, client, setup_api, repetition, monkeypatch, operation, first
):
    if operation == "recording":
        facts = repetition()
        sid = UUID(facts["sid"])
        attempt = start_ready(client, facts)
        rid = start_rec(client, facts, attempt).json()["recording_id"]
        module = assessment_repetition

        def write():
            return upload(client, facts, attempt, rid)
    else:
        sid, _ = create_formal(db, client, setup_api)
        root = f"/assessment/sessions/{sid}"
        headers = access(issue(client, sid))
        with Session(db) as session, session.begin():
            contexts = [
                {
                    "session_id": sid,
                    "session_task_id": task.session_task_id,
                    "attempt_id": start_attempt(
                        session, session_id=sid, session_task_id=task.session_task_id
                    ).attempt_id,
                }
                for task in ordered_tasks(session, sid)
            ]
        ctx = contexts[0]
        for context in contexts if operation == "close" else [ctx]:
            deliver(db, context)
        if operation == "close":
            with Session(db) as session, session.begin():
                for context in contexts:
                    submit(session, context)
        base = f"{root}/tasks/{ctx['session_task_id']}"
        module = assessment_operations

        def write():
            if operation == "close":
                return client.post(
                    root + "/close", headers=headers, json={"close_request_id": "close"}
                )
            if operation == "submit":
                return client.post(
                    base + "/submissions/instruction",
                    headers=headers,
                    json={
                        "attempt_id": str(ctx["attempt_id"]),
                        "submit_request_id": "submit",
                        "selected_choice_id": "A",
                    },
                )
            return client.post(
                base + "/redo",
                headers=headers,
                json={"redo_request_id": "redo", "expected_attempt_id": str(ctx["attempt_id"])},
            )

    entered, competing, release = Event(), Event(), Event()
    original = module.confirm_write_access

    def held(*args):
        if first == "write":
            original(*args)
        entered.set()
        assert release.wait(10)
        if first == "terminate":
            original(*args)

    def observe(conn, cursor, statement, parameters, context, executemany):
        if "assessment_sessions" in statement and "FOR UPDATE" in statement:
            competing.set()

    monkeypatch.setattr(module, "confirm_write_access", held)
    with ThreadPoolExecutor(2) as pool:
        pending_write = pool.submit(write)
        assert entered.wait(10)
        try:
            if first == "write":
                event.listen(db, "before_cursor_execute", observe)
                pending_end = pool.submit(terminate, client, sid)
                assert competing.wait(10)
                release.set()
                assert pending_write.result(timeout=10).status_code == 200
                assert pending_end.result(timeout=10).status_code == (
                    409 if operation == "close" else 200
                )
            else:
                assert terminate(client, sid).status_code == 200
                release.set()
                assert pending_write.result(timeout=10).status_code == 401
        finally:
            release.set()
            if first == "write":
                event.remove(db, "before_cursor_execute", observe)

    with Session(db) as session:
        closed = operation == "close" and first == "write"
        assert session.get(AssessmentSession, sid).status == (
            "INPUT_CLOSED" if closed else "TERMINATED"
        )
        assert (
            session.scalar(select(CloseManifest).where(CloseManifest.session_id == sid)) is not None
        ) == closed
        if operation == "recording":
            assert session.get(Recording, UUID(rid)).status == (
                "SAVED" if first == "write" else "STARTED"
            )
        if operation == "redo":
            task = session.get(SessionTask, ctx["session_task_id"])
            assert (task.current_attempt_id != ctx["attempt_id"]) == (first == "write")
        if operation == "submit":
            assert (
                session.scalar(select(Submission).where(Submission.attempt_id == ctx["attempt_id"]))
                is not None
            ) == (first == "write")
    if closed:
        with Session(db) as session, session.begin():
            assert settle_session(session, session_id=sid, registry=setup_api["registry"])
        assert terminate(client, sid).status_code == 409


def test_terminated_evaluation_candidates_do_not_block_active_sessions(
    db, client, context, tmp_path, monkeypatch
):
    unscheduled, task = submitted(db, context, tmp_path, SCOPE)
    assert terminate(client, task["session_id"]).status_code == 200
    failed, task = submitted(db, context, tmp_path, SCOPE)
    adapter = FakeAdapter("failure")
    runner = generic_runtime(db, adapter)
    monkeypatch.setattr(background, "BATCH_SIZE", 1)
    assert runner.run_once()
    (job,) = jobs_for(db, failed)
    assert job.status == "FAILED"
    sid = task["session_id"]
    assert terminate(client, sid).status_code == 200
    url = f"/teacher/sessions/{sid}/evaluation"
    assert client.get(url, headers=AUTH).json()["jobs"][0]["allowed_actions"] == []
    assert (
        client.post(
            f"{url}/jobs/{job.job_id}/retry", headers=AUTH, json={"expected_attempts": 1}
        ).status_code
        == 409
    )
    with (
        pytest.raises(ValueError, match="cannot be retried"),
        Session(db) as session,
        session.begin(),
    ):
        worker.authorize_retry(session, job.job_id)
    active, _ = submitted(db, context, tmp_path, SCOPE)
    runner.adapters[("fake", "1")] = FakeAdapter()
    assert runner.run_once()
    assert not runner.run_once()
    assert jobs_for(db, active)[0].status == "READY"
    with Session(db) as session:
        assert (
            session.scalar(
                select(EvaluationIntent.scheduled_at).where(
                    EvaluationIntent.submission_id == unscheduled
                )
            )
            is None
        )
        assert not jobs_for(db, unscheduled)


@pytest.mark.parametrize("dispatched", [False, True])
def test_termination_fences_evaluation_dispatch_and_keeps_late_facts(
    db, client, context, tmp_path, dispatched
):
    submission, task = submitted(db, context, tmp_path, SCOPE)
    adapter = FakeAdapter()
    runner = generic_runtime(db, adapter)
    with Session(db) as session, session.begin():
        assert worker.schedule(session, scope=SCOPE) == 1
    (job,) = jobs_for(db, submission)
    claim = worker.claim_job(
        db, job.job_id, registry=runner.registry, adapters=runner.adapters, lease=background.LEASE
    )
    assert claim is not None
    sid = task["session_id"]
    if not dispatched:
        assert terminate(client, sid).status_code == 200
        assert not worker.execute_claim(db, claim) and adapter.calls == 0
    else:
        entered, release = Event(), Event()
        evaluate = adapter.evaluate

        def held(*args):
            entered.set()
            assert release.wait(10)
            return evaluate(*args)

        adapter.evaluate = held
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(worker.execute_claim, db, claim)
            assert entered.wait(10)
            try:
                assert terminate(client, sid).status_code == 200
            finally:
                release.set()
            assert future.result(timeout=10)
        assert adapter.calls == 1
    assert not background.settlement_once(db, registry=runner.registry)
    with Session(db) as session:
        assert session.get(EvaluationJob, job.job_id).status == (
            "READY" if dispatched else "SKIPPED"
        )
        assert (
            session.scalar(select(RawEvaluation).where(RawEvaluation.job_id == job.job_id))
            is not None
        ) == dispatched
        for model in (CloseManifest, SettlementIntent, FinalScoreResult):
            assert session.scalar(select(func.count()).select_from(model)) == 0


def test_terminated_speaking_jobs_stop_before_dispatch_without_blocking_scan(
    db, client, speaking_routes
):
    runner, provider, submission, ids = speaking_routes
    with Session(db) as session:
        stored = session.get(Submission, submission)
        sid = session.get(SessionTask, stored.session_task_id).session_id
    assert speaking_qwen_worker.prepare(db, ids[0], runner.recordings, runner.derived, runner.tools)
    operation, token = speaking_qwen_worker.claim(db, ids[0], lease=background.LEASE)
    assert terminate(client, sid).status_code == 200
    assert not speaking_qwen_worker.execute(
        db, operation, token, runner.recordings, runner.derived, provider
    )
    assert not runner.run_once()  # Also excludes the local acoustic and generic jobs.
    assert provider.calls == 0
    with Session(db) as session:
        assert session.get(SpeakingFormalASRAttempt, token).status == "UNDISPATCHED"
    with (
        pytest.raises(ValueError, match="no longer current"),
        Session(db) as session,
        session.begin(),
    ):
        speaking_qwen_worker.authorize_retry(session, operation)


def test_terminated_dialogue_and_speaking_interaction_claims_never_send(db, client, runtime, flow):
    dialogue, runner = runtime
    upload_dialogue(dialogue)
    work = dialogue_worker.claim(db, scope=SCOPE)
    assert work is not None
    root, base, headers, aid = ready(client, flow)
    operation, _ = segment(client, root, base, headers, aid, "segment")
    asr = speaking_asr_worker.claim(db, operation, REQUIREMENT, scope=SCOPE)
    assert asr is not None
    assert terminate(client, work.session_id).status_code == 200
    assert terminate(client, root.rsplit("/", 1)[-1]).status_code == 200
    assert not dialogue_worker._dispatch(db, work)
    assert not speaking_asr_worker.execute(db, asr, runner.asr)
    assert runner.run_once() == 0
    assert runner.dialogue.asr.calls == [] and runner.asr.calls == 0


def test_terminated_speaking_guidance_and_pending_tts_are_not_dispatched(db, client, runtime, flow):
    _, runner = runtime
    root, base, headers, aid = ready(client, flow)
    help_id = request_help(client, base, headers, aid)
    work = speaking_guidance_worker.claim(
        db,
        help_id,
        prompt=interaction._prompt(runner.guidance_prompt),
        contract=runner.guidance_contract,
        scope=SCOPE,
    )
    assert work is not None
    assert terminate(client, root.rsplit("/", 1)[-1]).status_code == 200
    assert not speaking_guidance_worker.execute(db, work, runner.guidance)
    assert runner.guidance.calls == []

    other = ready(client, lambda _: new_speaking(db, client, root))
    request_help(client, *other[1:])
    assert runner._speaking_guidance()  # Persists guidance and queues TTS without calling it.
    assert terminate(client, other[0].rsplit("/", 1)[-1]).status_code == 200
    assert runner.run_once() == 0 and runner.tts.calls == []
