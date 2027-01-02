"""Teacher statistics over PostgreSQL sessions and immutable score snapshots."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_paper import draft
from test_publication import TEST_AUDIO_CONFIG
from test_teacher_api import AUTH

from app.auth.models import User
from app.media.fixed_audio import AudioStore
from app.papers.publication import publish, select_plugin
from app.scoring.settlement import settle_session
from app.sessions.assessment_session import (
    TEACHER_MANAGEMENT_SCOPE,
    AssessmentSession,
    create_session,
)
from app.sessions.close_manifest import close_session

pytest_plugins = ("test_flow01c_settlement",)

STATISTICS = "/teacher/sessions/statistics"
EMPTY = {"mean": None, "sample_count": 0}


def statistics(client, **params):
    response = client.get(STATISTICS, params=params, headers=AUTH)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def test_empty_statistics_and_teacher_permissions(db, client):
    assert client.get(STATISTICS).status_code == 401
    with Session(db) as session, session.begin():
        session.scalar(select(User)).role = "teacher"
    assert statistics(client, participant_id=str(uuid4())) == {
        "overview": {
            "participant_count": 0,
            "session_count": 0,
            "status_counts": {"IN_PROGRESS": 0, "INPUT_CLOSED": 0, "COMPLETED": 0, "TERMINATED": 0},
            "finalized_session_count": 0,
            "finalized_participant_count": 0,
            "progress_counts": {
                "IN_PROGRESS": 0,
                "PROCESSING": 0,
                "WAITING_REVIEW": 0,
                "COMPLETED": 0,
                "TERMINATED": 0,
            },
            "unlinked_session_count": 0,
            "valid_session_count": 0,
            "invalid_session_count": 0,
            "valid_finalized_session_count": 0,
            "valid_finalized_participant_count": 0,
        },
        "groups": [],
    }


def _finish(db, flow, payload):
    flow["plugin"].score_paper = lambda *_: payload
    with Session(db) as session, session.begin():
        assert settle_session(session, session_id=UUID(flow["sid"]), registry=flow["registry"])


def _finalize_unknown_grade(db, bank, tmp_path, registry):
    paper = draft(db, bank)
    with Session(db) as session, session.begin():
        select_plugin(
            session,
            paper_id=paper,
            expected_version=0,
            plugin_id="test-only",
            version="1",
            registry=registry,
        )
        publish(
            session,
            paper_id=paper,
            expected_version=1,
            registry=registry,
            audio_config=TEST_AUDIO_CONFIG,
        )
    with Session(db) as session, session.begin():
        owner = create_session(
            session,
            paper_id=paper,
            scope=TEACHER_MANAGEMENT_SCOPE,
            create_request_id="legacy",
            review_policy={"version": "v1", "default_ratio": 0},
            store=AudioStore(tmp_path),
            registry=registry,
        )
        close_session(session, session_id=owner.session_id, close_request_id="close")
        assert settle_session(session, session_id=owner.session_id, registry=registry)


def test_aggregate_sessions_and_people_separately(
    db, client, flow, bank, tmp_path, two_tasks, monkeypatch
):
    small = ("小班", "小班")
    first = flow(request_id="first", task_grades=small)
    second = flow(request_id="second", task_grades=small)
    other_version = flow(request_id="version-two", task_grades=small, plugin_version="2")
    middle = flow(request_id="middle", task_grades=("中班", "中班"))
    mixed = flow(request_id="mixed", task_grades=("中班", "小班"))
    waiting = flow(request_id="review", task_grades=small, ratio=1)
    flow(request_id="evaluation", task_grades=small, required=True)
    with Session(db) as session, session.begin():
        assert (
            settle_session(session, session_id=UUID(waiting["sid"]), registry=waiting["registry"])
            is None
        )

    _finish(
        db,
        first,
        {
            "total_score": 0,
            "total_score_percent": 0,
            "level": "不合格",
            "task_type_summaries": [
                {"task_type": "instruction", "score": 0, "weighted_score": 100}
            ],
        },
    )
    _finish(
        db,
        second,
        {
            "total": 4,
            "level": "良好",
            "task_type_summaries": [
                {"task_type": "instruction", "score": 2},
                {"task_type": "qa", "score": 3},
                {"task_type": "speaking", "score": None},
            ],
        },
    )
    _finish(db, other_version, {"total": 9})
    _finish(db, middle, {"total_score_percent": 50})
    _finish(db, mixed, {"total": 6})
    _finalize_unknown_grade(db, bank, tmp_path, mixed["registry"])

    with Session(db) as session:
        p_id = session.get(AssessmentSession, UUID(first["sid"])).participant_id
        assert session.get(AssessmentSession, two_tasks[0]["session_id"]).participant_id is None
        assert session.get(AssessmentSession, UUID(middle["sid"])).participant_id == p_id
    update = client.patch(
        f"/teacher/participants/{p_id}",
        headers=AUTH,
        json={"grade_level": "大班", "kindergarten": "样例园", "class_name": "样例班"},
    )
    assert update.status_code == 200

    def forbidden(*args, **kwargs):
        raise AssertionError("Statistics must only read persisted results")

    monkeypatch.setattr("app.scoring.settlement.settle_session", forbidden)
    monkeypatch.setattr(first["plugin"], "score_paper", forbidden)
    monkeypatch.setattr(first["plugin"], "score_task", forbidden)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lstrip().split(None, 1)[0].upper())

    event.listen(db, "before_cursor_execute", capture)
    try:
        result = statistics(client, limit=1, offset=100)
    finally:
        event.remove(db, "before_cursor_execute", capture)
    assert set(statements) == {"SET", "SELECT"}
    assert result["overview"] == {
        "participant_count": 1,
        "session_count": 9,
        "status_counts": {"IN_PROGRESS": 1, "INPUT_CLOSED": 2, "COMPLETED": 6, "TERMINATED": 0},
        "finalized_session_count": 6,
        "finalized_participant_count": 1,
        "progress_counts": {
            "IN_PROGRESS": 1,
            "PROCESSING": 1,
            "WAITING_REVIEW": 1,
            "COMPLETED": 6,
            "TERMINATED": 0,
        },
        "unlinked_session_count": 2,
        "valid_session_count": 9,
        "invalid_session_count": 0,
        "valid_finalized_session_count": 6,
        "valid_finalized_participant_count": 1,
    }
    groups = {
        (tuple(group["assessment_grade_levels"]), group["plugin_version"]): group
        for group in result["groups"]
    }
    assert all(group["plugin_id"] == "test-only" for group in groups.values())
    assert set(groups) == {
        (("小班",), "1"),
        (("小班",), "2"),
        (("中班",), "1"),
        (("中班", "小班"), "1"),
        ((), "1"),
    }
    small_v1 = groups[(small[:1], "1")]
    assert small_v1["finalized_session_count"] == 2
    assert small_v1["assessment_grade_kind"] == "SINGLE"
    assert small_v1["assessment_grade_level"] == "小班"
    assert small_v1["final_total_score"] == {"mean": 2.0, "sample_count": 2}
    assert small_v1["final_total_score_percent"] == {"mean": 0.0, "sample_count": 1}
    assert small_v1["level_counts"] == {"优秀": 0, "良好": 1, "合格": 0, "不合格": 1}
    assert small_v1["task_type_scores"] == {
        "instruction": {"mean": 1.0, "sample_count": 2},
        "qa": {"mean": 3.0, "sample_count": 1},
        "dialogue": EMPTY,
        "speaking": EMPTY,
        "repetition": EMPTY,
    }
    assert groups[(("小班",), "2")]["final_total_score"] == {"mean": 9.0, "sample_count": 1}
    assert groups[(("中班",), "1")]["final_total_score"] == EMPTY
    assert groups[(("中班", "小班"), "1")]["assessment_grade_kind"] == "MIXED"
    assert groups[((), "1")]["assessment_grade_kind"] == "UNKNOWN"

    filtered = statistics(
        client,
        participant_id=str(p_id),
        grade_level="大班",
        kindergarten="样例园",
        class_name="样例班",
        assessment_grade_level="小班",
        status="COMPLETED",
        created_to=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    )
    assert filtered["overview"]["participant_count"] == 1
    assert filtered["overview"]["session_count"] == 4
    assert len(filtered["groups"]) == 3
    with Session(db) as session:
        paper_id = session.scalar(
            select(AssessmentSession.paper_id).where(
                AssessmentSession.session_id == UUID(first["sid"])
            )
        )
    assert statistics(client, paper_id=str(paper_id))["groups"] == [
        small_v1
        | {
            "finalized_session_count": 1,
            "final_total_score": {"mean": 0.0, "sample_count": 1},
            "level_counts": {"优秀": 0, "良好": 0, "合格": 0, "不合格": 1},
            "task_type_scores": {
                "instruction": {"mean": 0.0, "sample_count": 1},
                "qa": EMPTY,
                "dialogue": EMPTY,
                "speaking": EMPTY,
                "repetition": EMPTY,
            },
        }
    ]
    assert (
        statistics(client, created_from=(datetime.now(UTC) + timedelta(hours=1)).isoformat())[
            "groups"
        ]
        == []
    )
    assert client.get(STATISTICS, headers=first["headers"]).status_code == 401
