"""Participant profile and formal Session identity contracts."""

from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_assessment_http import access, issue
from test_teacher_api import AUTH

from app.auth.models import User
from app.papers.paper import PaperEntry
from app.sessions.assessment_session import AssessmentSession
from app.taskbank.models import TaskRevision

pytest_plugins = ("test_assessment_http",)

PROFILES = "/teacher/participants"
CREATE = "/teacher/assessment/sessions"


def profile(client, code, **fields):
    response = client.post(
        PROFILES, headers=AUTH, json={"participant_code": code, "name": "Same name", **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_profile_management_and_identity(db, client):
    with Session(db) as session, session.begin():
        session.scalar(select(User)).role = "teacher"
    headers_without_csrf = {"Cookie": AUTH["Cookie"]}
    data = {"participant_code": "ABC", "name": "Same name"}
    assert client.get(PROFILES).status_code == 401
    assert client.post(PROFILES, headers=headers_without_csrf, json=data).status_code == 403
    first = profile(client, " ABC ")
    second = profile(
        client, "DEF", grade_level="custom", kindergarten="Garden", class_name="Class A", age=5
    )
    assert first["participant_code"] == "ABC"
    assert first["participant_id"] != second["participant_id"]
    assert first["name"] == second["name"]
    assert all(
        first[f] is None
        for f in ("grade_level", "kindergarten", "class_name", "age", "gender", "notes")
    )
    assert first["updated_at"] == first["created_at"]
    assert client.post(PROFILES, headers=AUTH, json=data).status_code == 409
    assert client.post(PROFILES, headers=AUTH, json={**data, "name": " "}).status_code == 422
    url = f"{PROFILES}/{second['participant_id']}"
    detail = client.get(url, headers=AUTH)
    assert detail.status_code == 200 and detail.headers["cache-control"] == "no-store"
    assert detail.json() == second
    assert client.get(f"{PROFILES}/{uuid4()}", headers=AUTH).status_code == 404
    assert client.get(
        PROFILES, params={"name": "ame", "limit": 1, "offset": 1}, headers=AUTH
    ).json() == {
        "items": [second],
        "total": 2,
        "limit": 1,
        "offset": 1,
    }
    for key in ("participant_code", "grade_level", "kindergarten", "class_name"):
        page = client.get(PROFILES, params={key: second[key]}, headers=AUTH).json()
        assert page["items"] == [second] and page["total"] == 1
    assert client.get(PROFILES, params={"name": "%"}, headers=AUTH).json()["total"] == 0
    assert client.patch(url, headers=AUTH, json={"participant_code": "ABC"}).status_code == 409
    assert (
        client.patch(url, headers=headers_without_csrf, json={"name": "Changed"}).status_code == 403
    )
    assert client.patch(url, headers=AUTH, json={"name": None}).status_code == 422
    patched = client.patch(
        url,
        headers=AUTH,
        json={"participant_code": "NEW", "name": "Changed", "age": None, "notes": "Test"},
    )
    assert patched.status_code == 200
    changed = patched.json()
    assert changed["participant_id"] == second["participant_id"]
    assert changed["created_at"] == second["created_at"]
    assert changed["updated_at"] != second["updated_at"]
    assert changed["age"] is None and changed["class_name"] == "Class A"
    assert client.get(url, headers=AUTH).json() == changed


def test_formal_session_participant_binding_and_history(db, client, setup_api, two_tasks):
    p = profile(client, "P1")
    paper_id = setup_api["paper_id"]
    with Session(db) as session:
        paper_grades = set(
            session.scalars(
                select(TaskRevision.grade_level)
                .join(PaperEntry, PaperEntry.task_revision_id == TaskRevision.task_revision_id)
                .where(PaperEntry.paper_id == paper_id)
            )
        )
    assert paper_grades and "different-grade" not in paper_grades
    other = profile(client, "P2", grade_level="different-grade")
    p_id, other_id = p["participant_id"], other["participant_id"]
    base = {
        "paper_id": str(paper_id),
        "create_request_id": "one",
        "review_policy": {"version": "v1", "default_ratio": 0},
    }
    assert client.post(CREATE, headers=AUTH, json=base).status_code == 422
    assert (
        client.post(CREATE, headers=AUTH, json={**base, "participant_id": str(uuid4())}).status_code
        == 404
    )

    def create(participant_id, request):
        response = client.post(
            CREATE,
            headers=AUTH,
            json={**base, "participant_id": participant_id, "create_request_id": request},
        )
        assert response.status_code == 200, response.text
        assert response.json()["participant_id"] == participant_id
        return response.json()["session_id"]

    sid = create(p_id, "one")
    assert create(p_id, "one") == sid
    assert (
        client.post(CREATE, headers=AUTH, json={**base, "participant_id": other_id}).status_code
        == 409
    )
    second = create(p_id, "two")
    assert sid != second
    other_sid = create(other_id, "three")
    assert client.post(CREATE, headers=AUTH, json=base).status_code == 409

    p_history = client.get(f"{PROFILES}/{p_id}/sessions", headers=AUTH).json()
    assert p_history["total"] == 2
    assert {row["session_id"] for row in p_history["items"]} == {sid, second}
    assert all(
        row["participant"]
        == {
            key: p[key]
            for key in (
                "participant_id",
                "participant_code",
                "name",
                "grade_level",
                "age",
                "gender",
                "kindergarten",
                "class_name",
            )
        }
        for row in p_history["items"]
    )
    other_history = client.get(f"{PROFILES}/{other_id}/sessions", headers=AUTH).json()
    assert [row["session_id"] for row in other_history["items"]] == [other_sid]
    assert client.get(f"{PROFILES}/{uuid4()}/sessions", headers=AUTH).status_code == 404
    page = client.get("/teacher/sessions", params={"participant_id": p_id}, headers=AUTH)
    assert page.json() == p_history
    scoring = client.get(f"/teacher/sessions/{sid}/scoring", headers=AUTH)
    assert scoring.json()["participant"] == {
        key: p[key] for key in ("participant_id", "participant_code", "name")
    }
    profile_change = {
        "grade_level": "current-grade",
        "kindergarten": "Test garden",
        "class_name": "Class",
        "gender": "example",
        "age": 5,
        "name": "Child %_ sample",
    }
    assert client.patch(f"{PROFILES}/{p_id}", headers=AUTH, json=profile_change).status_code == 200
    first, last = p_history["items"]
    grade = next(iter(paper_grades))
    filters = {
        "participant_id": p_id,
        "participant_code": " P1 ",
        "name": "%_",
        "kindergarten": profile_change["kindergarten"],
        "class_name": profile_change["class_name"],
        "grade_level": profile_change["grade_level"],
        "assessment_grade_level": grade,
        "paper_id": str(paper_id),
        "status": "IN_PROGRESS",
        "created_from": last["created_at"],
        "created_to": (
            datetime.fromisoformat(first["created_at"]) + timedelta(microseconds=1)
        ).isoformat(),
    }
    page = client.get(
        "/teacher/sessions", params={**filters, "limit": 1, "offset": 1}, headers=AUTH
    )
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    (item,) = page.json()["items"]
    assert item["session_id"] == last["session_id"]
    assert page.json()["total"] == 2
    assert item["assessment_grade_level"] == grade
    assert all(item["participant"][key] == value for key, value in profile_change.items())
    assert not item["ready"] and item["automatic_total_score"] is None
    assert item["final_total_score"] is None and item["final_total_score_percent"] is None
    assert item["final_level"] is None and all(
        value is None for value in item["task_type_scores"].values()
    )
    for key, value in (
        ("assessment_grade_level", "current-grade"),
        ("grade_level", grade),
        ("paper_id", str(uuid4())),
        ("status", "COMPLETED"),
    ):
        assert (
            client.get("/teacher/sessions", params={**filters, key: value}, headers=AUTH).json()[
                "total"
            ]
            == 0
        )
    exclusive = client.get(
        "/teacher/sessions",
        params={**filters, "created_to": first["created_at"]},
        headers=AUTH,
    ).json()
    assert [item["session_id"] for item in exclusive["items"]] == [last["session_id"]]
    legacy = client.get(f"/teacher/sessions/{two_tasks[0]['session_id']}/result", headers=AUTH)
    assert legacy.json()["participant"] is None and legacy.headers["cache-control"] == "no-store"

    credential = access(issue(client, sid))
    child = client.get(f"/assessment/sessions/{sid}", headers=credential)
    assert (
        child.status_code == 200
        and "participant_id" not in child.json()
        and "participant" not in child.json()
    )
    assert client.get(f"/assessment/sessions/{second}", headers=credential).status_code == 401
    assert client.get(f"/assessment/sessions/{other_sid}", headers=credential).status_code == 401
    assert client.get(f"{PROFILES}/{p_id}", headers=credential).status_code == 401

    with (
        pytest.raises(DBAPIError, match="session identity and review policy are immutable"),
        db.begin() as connection,
    ):
        connection.execute(
            update(AssessmentSession)
            .where(AssessmentSession.session_id == UUID(sid))
            .values(participant_id=UUID(other_id))
        )


@pytest.mark.db_isolated
def test_participant_migration_preserves_existing_sessions(db, client, two_tasks):
    sid = two_tasks[0]["session_id"]
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with db.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "0032_dialogue_worker")
        connection.commit()
        before = connection.execute(
            text(
                "SELECT paper_id, status, review_policy FROM assessment_sessions WHERE session_id=:sid"
            ),
            {"sid": sid},
        ).one()
        command.upgrade(config, "head")
        after = connection.execute(
            text(
                "SELECT paper_id, status, review_policy, participant_id FROM assessment_sessions WHERE session_id=:sid"
            ),
            {"sid": sid},
        ).one()
        assert after[:3] == before and after.participant_id is None
        assert connection.scalar(text("SELECT count(*) FROM participants")) == 0
        connection.commit()
    assert (
        client.get(f"/teacher/sessions/{sid}/scoring", headers=AUTH).json()["participant"] is None
    )
    profile(client, "ORPHAN")
    with db.connect() as connection:
        config.attributes["connection"] = connection
        with pytest.raises(
            DBAPIError, match="participant profiles and session associations must be preserved"
        ):
            command.downgrade(config, "0032_dialogue_worker")
        connection.rollback()
        assert connection.scalar(text("SELECT count(*) FROM participants")) == 1
