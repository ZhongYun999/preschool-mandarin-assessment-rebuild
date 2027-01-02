"""Validity controls the reporting sample independently of session progress."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from uuid import UUID

from sqlalchemy import event
from sqlalchemy.orm import Session
from test_assessment_http import create_body
from test_result_export import _export, _rows
from test_teacher_api import AUTH

from app.scoring.settlement import settle_session
from app.sessions.assessment_session import AssessmentSession
from app.sessions.close_manifest import CloseManifest

pytest_plugins = ("test_flow01c_settlement",)

ROOT = "/teacher/sessions"
VALIDITY_FIELDS = {"valid", "invalidated_at", "invalidated_by", "invalid_reason"}


def change(client, sid, valid, reason=None, headers=AUTH):
    return client.patch(
        f"{ROOT}/{sid}/validity", headers=headers, json={"valid": valid, "reason": reason}
    )


def settle(db, facts):
    with Session(db) as session, session.begin():
        assert settle_session(session, session_id=UUID(facts["sid"]), registry=facts["registry"])


def test_validity_idempotency_reporting_and_export(db, client, flow):
    closed = flow(request_id="closed")
    valid = flow(request_id="valid")
    sid = closed["sid"]
    with Session(db) as session:
        owner = session.get(AssessmentSession, UUID(sid))
        participant_id = str(owner.participant_id)
        paper_id = owner.paper_id
    response = client.post(
        "/teacher/assessment/sessions", headers=AUTH, json=create_body(db, paper_id, "terminate")
    )
    assert response.status_code == 200
    terminated = response.json()["session_id"]
    assert change(client, terminated, False).status_code == 409
    assert change(client, terminated, True).status_code == 409
    assert client.post(f"{ROOT}/{terminated}/terminate", headers=AUTH).status_code == 200
    assert change(client, terminated, True).status_code == 409
    assert change(client, terminated, False).json()["valid"] is False
    assert change(client, sid, False, headers={}).status_code == 401
    assert change(client, sid, False, headers={"Cookie": AUTH["Cookie"]}).status_code == 403

    marked = change(client, sid, False, "=1+1")
    assert marked.status_code == 200 and marked.headers["cache-control"] == "no-store"
    mark = marked.json()
    assert mark["status"] == "INPUT_CLOSED" and mark["valid"] is False
    assert mark["invalidated_by"] and mark["invalidated_at"]
    assert change(client, sid, False, "second reason").json() == mark
    assert change(client, sid, True).json()["valid"] is True
    mark = change(client, sid, False, "=1+1").json()

    closed["plugin"].score_paper = lambda *_: {
        "total_score": 4,
        "total_score_percent": 80,
        "level": "良好",
        "task_type_summaries": [{"task_type": "instruction", "score": 4}],
    }
    valid["plugin"].score_paper = lambda *_: {
        "total_score": 0,
        "total_score_percent": 0,
        "level": "不合格",
        "task_type_summaries": [{"task_type": "instruction", "score": 0}],
    }
    settle(db, closed)
    settle(db, valid)
    result = client.get(f"{ROOT}/{sid}/result", headers=AUTH).json()
    assert result["status"] == "COMPLETED" and result["final_total_score"] == 4
    assert change(client, sid, False, "third reason").json() == {**mark, "status": "COMPLETED"}
    for path in ("result", "scoring", "reviews"):
        view = client.get(f"{ROOT}/{sid}/{path}", headers=AUTH)
        assert view.status_code == 200 and view.headers["cache-control"] == "no-store"
        assert {key: view.json()[key] for key in VALIDITY_FIELDS} == {
            key: mark[key] for key in VALIDITY_FIELDS
        }

    history = f"/teacher/participants/{participant_id}/sessions"
    assert client.get(history, headers=AUTH).json()["total"] == 3
    for index in (0, 1):
        page = client.get(
            ROOT,
            headers=AUTH,
            params={
                "participant_id": participant_id,
                "validity": "INVALID",
                "limit": 1,
                "offset": index,
            },
        ).json()
        assert page["total"] == 2
        assert page["items"][0]["session_id"] == (terminated if index == 0 else sid)
    assert client.get(history, headers=AUTH, params={"validity": "VALID"}).json()["total"] == 1
    assert (
        client.get(
            ROOT,
            headers=AUTH,
            params={"participant_id": participant_id, "validity": "INVALID", "status": "COMPLETED"},
        ).json()["total"]
        == 1
    )

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    def stats(**params):
        return client.get(
            f"{ROOT}/statistics", headers=AUTH, params={"participant_id": participant_id, **params}
        ).json()

    event.listen(db, "before_cursor_execute", capture)
    try:
        summary = stats()
        assert summary["overview"]["finalized_session_count"] == 2
        assert summary["overview"]["finalized_participant_count"] == 1
        assert summary["overview"]["valid_finalized_session_count"] == 1
        assert summary["overview"]["valid_finalized_participant_count"] == 1
        assert summary["overview"]["valid_session_count"] == 1
        assert summary["overview"]["invalid_session_count"] == 2
        assert stats(validity="INVALID")["groups"] == []
        (group,) = summary["groups"]
        assert (
            group["final_total_score"]
            == group["final_total_score_percent"]
            == {"mean": 0, "sample_count": 1}
        )
        assert group["task_type_scores"]["instruction"] == {"mean": 0, "sample_count": 1}
        assert group["level_counts"]["良好"] == 0
        for selection, ids in (
            ({"filters": {"participant_id": participant_id}}, {valid["sid"]}),
            (
                {"filters": {"participant_id": participant_id, "validity": "ALL"}},
                {valid["sid"], sid, terminated},
            ),
            (
                {"filters": {"participant_id": participant_id, "validity": "INVALID"}},
                {sid, terminated},
            ),
            ({"session_ids": [sid, terminated]}, {sid, terminated}),
        ):
            with closing(_export(client, selection)) as book:
                rows = {row["Session ID"].value: row for row in _rows(book["成绩总表"])}
                assert set(rows) == ids
                if sid in rows:
                    assert rows[sid]["无效原因"].value == "=1+1"
                    assert rows[sid]["无效原因"].data_type == "s"
                    assert rows[sid]["无效标记时间"].value
                    assert rows[sid]["最终总分"].value == 4
                    tasks = _rows(book["单题明细"])
                    assert all(
                        row["测评有效性"].value == "无效"
                        for row in tasks
                        if row["Session ID"].value in (sid, terminated)
                    )
                    assert all(
                        row["正式采用 Submission ID"].value
                        for row in tasks
                        if row["Session ID"].value == sid
                    )
                    assert all(
                        row["正式采用 Submission ID"].value is None
                        and row["最终采用分"].value is None
                        for row in tasks
                        if row["Session ID"].value == terminated
                    )
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert set(statements) == {"SET", "SELECT"}

    restored = change(client, sid, True).json()
    assert restored == change(client, sid, True, "ignored").json()
    assert restored["valid"] and all(restored[key] is None for key in VALIDITY_FIELDS - {"valid"})
    after = client.get(f"{ROOT}/{sid}/result", headers=AUTH).json()
    assert {k: v for k, v in after.items() if k not in VALIDITY_FIELDS} == {
        k: v for k, v in result.items() if k not in VALIDITY_FIELDS
    }
    (group,) = stats()["groups"]
    assert group["final_total_score"] == {"mean": 2, "sample_count": 2}
    assert group["final_total_score_percent"] == {"mean": 40, "sample_count": 2}
    assert group["task_type_scores"]["instruction"] == {"mean": 2, "sample_count": 2}
    assert group["level_counts"]["良好"] == 1


def test_validity_waits_for_concurrent_settlement(db, client, flow, monkeypatch):
    facts = flow()
    sid = facts["sid"]
    with Session(db) as session:
        assert session.get(CloseManifest, UUID(facts["manifest"])).session_id == UUID(sid)
    entered, competing, release = Event(), Event(), Event()
    original = facts["plugin"].score_paper

    def hold(*args):
        entered.set()
        assert release.wait(10)
        return original(*args)

    def observe(conn, cursor, statement, parameters, context, executemany):
        if "assessment_sessions" in statement and "FOR UPDATE" in statement:
            competing.set()

    monkeypatch.setattr(facts["plugin"], "score_paper", hold)
    with ThreadPoolExecutor(2) as pool:
        finishing = pool.submit(settle, db, facts)
        try:
            assert entered.wait(10)
            event.listen(db, "before_cursor_execute", observe)
            try:
                invalidating = pool.submit(change, client, sid, False)
                assert competing.wait(10)
            finally:
                event.remove(db, "before_cursor_execute", observe)
        finally:
            release.set()
        finishing.result(timeout=10)
        marked = invalidating.result(timeout=10)
    assert marked.status_code == 200
    assert marked.json()["status"] == "COMPLETED" and marked.json()["valid"] is False
    result = client.get(f"{ROOT}/{sid}/result", headers=AUTH).json()
    assert result["ready"] and result["final_total_score"] == 1 and not result["valid"]
