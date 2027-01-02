"""Formal evaluation recovery through the teacher HTTP boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import test_background_worker
import test_flow01c_settlement
import test_speaking_checkpoint_a
from auth_helpers import AUTH
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_background_worker import WORKBENCH, generic_runtime, submitted
from test_evaluation_worker import FakeAdapter

from app.api.teacher_auth import COOKIE_NAME, csrf_token, dummy_hash, token_digest
from app.auth.models import AuthSession, User
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.evaluation.speaking_asr_models import SpeakingFormalASROperation
from app.sessions.assessment_session import AssessmentSession, redo_attempt
from app.workers import background

pytest_plugins = ("test_teacher_api", "test_submission")
speaking_routes = test_background_worker.speaking_routes
settlement_flow = test_flow01c_settlement.flow
flow = test_speaking_checkpoint_a.flow


def path(session_id):
    return f"/teacher/sessions/{session_id}/evaluation"


def diagnostics(client, url):
    result = client.get(url, headers=AUTH)
    assert result.status_code == 200, result.text
    assert result.headers["Cache-Control"] == "no-store"
    return result.json()


def retry(client, url, attempts, **fields):
    return client.post(url, headers=AUTH, json={"expected_attempts": attempts, **fields})


def teacher_headers(db):
    token = "test-evaluation-teacher"
    with Session(db) as session, session.begin():
        teacher = User(
            username="recovery-teacher",
            display_name="测试教师",
            password_hash=dummy_hash,
            role="teacher",
            is_active=True,
        )
        session.add(teacher)
        session.flush()
        session.add(
            AuthSession(
                user_id=teacher.user_id,
                token_digest=token_digest(token),
                expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    return {"Cookie": f"{COOKIE_NAME}={token}", "X-CSRF-Token": csrf_token(token)}


def test_generic_failure_recovery_and_automatic_settlement(db, client, settlement_flow):
    facts = settlement_flow(required=True)
    adapter = FakeAdapter("failure")
    runner = replace(
        background.build_evaluation_worker(db),
        registry=facts["registry"],
        adapters={("fake", "1"): adapter},
    )
    url = path(facts["sid"])
    assert diagnostics(client, url)["jobs"] == []
    assert runner.run_once() and adapter.calls == 2
    assert not background.settlement_once(db, registry=facts["registry"])
    teacher = teacher_headers(db)
    assert client.get(url, headers=teacher).status_code == 200
    for job in diagnostics(client, url)["jobs"]:
        assert job["status"] == "FAILED"
        assert job["error_code"] == "TEMPORARY_FAILURE"
        assert job["allowed_actions"] == ["RETRY"]
        assert job["session_task_id"] in {task["session_task_id"] for task in facts["tasks"]}
        assert job["submission_id"] in facts["submissions"]
        retry_url = f"{url}/jobs/{job['job_id']}/retry"
        assert client.get(url).status_code == 401
        assert client.get(url, headers=facts["headers"]).status_code == 401
        assert (
            client.post(retry_url, headers={"Cookie": AUTH["Cookie"]}, json={}).status_code == 403
        )

        def authorize(target, attempts):
            return client.post(
                target, headers=teacher, json={"expected_attempts": attempts}
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(authorize, [retry_url] * 2, [job["attempts"]] * 2)) == [202, 409]
    assert adapter.calls == 2
    runner.adapters[("fake", "1")] = FakeAdapter()
    assert runner.run_once()
    assert background.settlement_once(db, registry=facts["registry"])
    with Session(db) as session:
        assert session.get(AssessmentSession, UUID(facts["sid"])).status == "COMPLETED"
        raw = session.scalars(select(RawEvaluation)).all()
        assert [row.status for row in raw].count("FAILED") == 2
        assert [row.status for row in raw].count("READY") == 2
    views = diagnostics(client, url)["jobs"]
    assert len(views) == 2 and all(row["allowed_actions"] == [] for row in views)
    assert retry(client, f"{url}/jobs/{views[0]['job_id']}/retry", 2).status_code == 409


def test_unknown_stale_cross_scope_and_superseded(db, client, context, tmp_path):
    official, task = submitted(db, context, tmp_path, background.TEACHER_MANAGEMENT_SCOPE)
    outside, workbench_task = submitted(db, context, tmp_path, WORKBENCH)
    other, other_task = submitted(db, context, tmp_path, background.TEACHER_MANAGEMENT_SCOPE)
    url = path(task["session_id"])
    runner = generic_runtime(db, FakeAdapter("unknown"))
    assert runner.run_once()
    job = diagnostics(client, url)["jobs"][0]
    assert job["submission_id"] == str(official)
    assert job["status"] == "UNKNOWN" and job["retry_requires_accept_unknown"]
    assert job["error_code"] == "EXTERNAL_OUTCOME_UNKNOWN"
    retry_url = f"{url}/jobs/{job['job_id']}/retry"
    assert retry(client, retry_url, 1).status_code == 409
    assert retry(client, retry_url, 1, accept_unknown="true").status_code == 422
    assert retry(client, retry_url, 1, accept_unknown=True).status_code == 202
    assert runner.run_once()
    assert retry(client, retry_url, 1, accept_unknown=True).status_code == 409
    assert diagnostics(client, url)["jobs"][0]["attempts"] == 2

    assert (
        retry(
            client,
            f"{path(other_task['session_id'])}/jobs/{job['job_id']}/retry",
            2,
            accept_unknown=True,
        ).status_code
        == 404
    )
    with Session(db) as session, session.begin():
        from app.evaluation.worker import schedule

        assert schedule(session) == 1
        other_job = session.scalar(
            select(EvaluationJob.job_id).where(EvaluationJob.submission_id == outside)
        )
        assert session.scalar(
            select(EvaluationJob.job_id).where(EvaluationJob.submission_id == other)
        )
    workbench = path(workbench_task["session_id"])
    assert client.get(workbench, headers=AUTH).status_code == 404
    assert retry(client, f"{workbench}/jobs/{other_job}/retry", 1).status_code == 404

    with Session(db) as session, session.begin():
        redo_attempt(
            session,
            session_id=task["session_id"],
            session_task_id=task["session_task_id"],
            expected_attempt_id=task["attempt_id"],
            redo_request_id="recovery-redo",
        )
    assert diagnostics(client, url)["jobs"] == []
    assert retry(client, retry_url, 2, accept_unknown=True).status_code == 409


def test_speaking_retry_only_failed_segment(db, client, speaking_routes):
    runner, provider, submission, ids = speaking_routes
    provider.fail = 2
    assert runner.run_once()
    assert provider.calls == 2
    with Session(db) as session:
        from app.sessions.assessment_session import SessionTask
        from app.sessions.submission import Submission

        sub = session.get(Submission, submission)
        sid = session.get(SessionTask, sub.session_task_id).session_id
    url = path(sid)
    job = next(row for row in diagnostics(client, url)["jobs"] if row["job_id"] == str(ids[0]))
    assert job["status"] == "FAILED" and job["allowed_actions"] == []
    good, failed = job["segments"]
    assert good["status"] == "READY" and good["allowed_actions"] == []
    assert failed["status"] == "FAILED" and failed["error_code"] == "ASR_QUOTA"
    assert failed["allowed_actions"] == ["RETRY"]
    parent = f"{url}/jobs/{job['job_id']}"
    action = f"{parent}/segments/{failed['operation_id']}/retry"
    assert retry(client, f"{parent}/retry", 1).status_code == 409
    assert retry(client, f"{parent}/segments/{good['operation_id']}/retry", 1).status_code == 409
    assert retry(client, f"{parent}/segments/{uuid4()}/retry", 1).status_code == 404
    assert (
        retry(client, f"{url}/jobs/{ids[1]}/segments/{failed['operation_id']}/retry", 1).status_code
        == 404
    )
    assert retry(client, action, 1).status_code == 202
    assert retry(client, action, 1).status_code == 409
    assert provider.calls == 2
    recognize = provider.recognize

    def ambiguous(data, params):
        recognize(data, params)
        raise TimeoutError("private provider response")

    provider.recognize = ambiguous
    runner.run_once()
    assert provider.calls == 3
    refreshed = next(
        row for row in diagnostics(client, url)["jobs"] if row["job_id"] == job["job_id"]
    )["segments"][1]
    assert refreshed["status"] == "UNKNOWN" and refreshed["retry_requires_accept_unknown"]
    assert "private provider response" not in str(refreshed)
    assert retry(client, action, 1).status_code == 409
    assert retry(client, action, 2).status_code == 409
    assert retry(client, action, 2, accept_unknown=True).status_code == 202
    provider.recognize = recognize
    runner.run_once()
    assert provider.calls == 4
    with Session(db) as session:
        assert session.get(EvaluationJob, ids[0]).status == "READY"
        assert (
            session.get(SpeakingFormalASROperation, UUID(good["operation_id"])).result["text"]
            == "fixture-1"
        )
