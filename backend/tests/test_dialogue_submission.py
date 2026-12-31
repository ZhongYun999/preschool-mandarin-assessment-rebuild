"""Explicit Dialogue submission through HTTP, offline workers and PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_dialogue_http import GUIDE, QUESTION
from test_dialogue_worker import drain, upload, worker
from test_publication import TestPlugin

from app.papers.paper import EvaluationPlan
from app.scoring.registry import EvaluationContract, Registry
from app.sessions.assessment_session import Attempt
from app.sessions.close_manifest import CloseManifestEntry
from app.sessions.submission import EvaluationIntent, Submission
from app.task_types.dialogue import Recognition

pytest_plugins = ("test_dialogue_http",)


def finish(a, request="finish", **extra):
    return a.client.post(
        a.url + "/submissions/dialogue",
        headers=a.headers,
        json={"attempt_id": a.aid, "finish_request_id": request, **extra},
    )


def close(a):
    return a.client.post(a.root + "/close", headers=a.headers, json={"close_request_id": "close"})


def complete(a, tmp_path):
    w = worker(a, tmp_path)
    for _ in range(a.flow.target):
        upload(a)
        drain(w)
    assert not a.state()["submission_exists"]
    assert a.state()["allowed_actions"] == ["FINISH_DIALOGUE", "REDO_ATTEMPT"]
    return w


def test_guided_manifest_and_sealed_projection(guided, tmp_path, monkeypatch):
    a = guided
    w = worker(a, tmp_path)
    assert finish(a).status_code == 409
    guide = a.play("guide", "GUIDE")
    a.finish(guide)
    first = a.play("first")
    a.finish(first)
    a.finish(a.play("failed", "USER_REPLAY"), False)
    replay = a.play("replay", "USER_REPLAY")
    a.finish(replay)
    a.finish(replay)
    r = a.record()
    assert finish(a).status_code == 409
    assert a.upload(r).status_code == 200
    assert finish(a).status_code == 409
    w.asr.payload = {
        "status": "NO_TEXT",
        "text": "",
        "confirmed_no_speech": True,
        "reason": "silence",
    }
    drain(w)
    assert finish(a).status_code == 409
    first_id = a.turn
    second = upload(a)
    w.asr.payload = {"status": "TEXT", "text": "answer"}
    drain(w)
    assert finish(a, turns=[]).status_code == 422
    assert finish(a, finish_request_id=" ").status_code == 422
    before = a.state()
    assert not before["submission_exists"] and "FINISH_DIALOGUE" in before["allowed_actions"]
    response = finish(a)
    assert response.status_code == 200
    result = response.json()
    assert result == {
        "submission_id": result["submission_id"],
        "attempt_id": a.aid,
        "status": "ACCEPTED",
    }
    with Session(a.db) as db:
        row = db.get(Submission, UUID(result["submission_id"]))
        data = row.inputs
        assert data["target_rounds"] == 2 and data["schema"] == "dialogue-input-v1"
        assert data["paper_entry_id"] == before["paper_entry_id"]
        assert data["guide_playback_id"] == guide["playback_id"]
        assert data["replay_count"] == 1
        assert db.scalar(select(EvaluationIntent)) is None
        turns = data["turns"]
        assert [t["turn_id"] for t in turns] == [first_id, a.turn]
        assert [t["position"] for t in turns] == [1, 2]
        assert [t["question"] for t in turns] == [QUESTION, "again?"]
        assert [t["source"] for t in turns] == ["PRESET", "LLM"]
        assert turns[0]["audio_id"] != turns[1]["audio_id"] == before["dialogue"]["audio_id"]
        assert turns[0]["initial_playback_id"] == first["playback_id"]
        assert turns[0]["replay_playback_ids"] == [replay["playback_id"]]
        assert [t["replay_count"] for t in turns] == [1, 0]
        assert [t["recording_id"] for t in turns] == [r["recording_id"], second["recording_id"]]
        assert turns[0]["sha256"] == turns[1]["sha256"] == a.flow.upload[0].sha256
        assert turns[0]["asr"]["semantic"] == "NO_RECOGNIZED_SPEECH"
        assert turns[0]["asr"]["transcript"] == "" and turns[0]["asr"]["reason"] == "silence"
        assert turns[1]["asr"]["transcript"] == "answer"
        assert all(
            k not in str(data) for k in (GUIDE, "system_prompt", "ai_followup_scope", "payload")
        )
    w.prompt_file.unlink()
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "7")

    def forbidden(*args):
        pytest.fail("sealed query read recording")

    for method in ("read", "verify", "path"):
        monkeypatch.setattr(a.flow.upload[-1], method, forbidden)
    state = a.state()
    assert a.state() == state and state["attempt_status"] == "SEALED"
    assert state["dialogue"]["submission_id"] == result["submission_id"]
    assert state["allowed_actions"] == ["REDO_ATTEMPT"]
    assert "storage_ref" not in str(state) and "evidence_id" not in str(state)
    assert not w.run_once()
    a.play("late", "USER_REPLAY", 409)
    a.record("late", 409)
    assert finish(a).json() == result
    assert finish(a, "different").status_code == 409
    assert close(a).status_code == 200
    assert finish(a).json() == result
    assert not a.state()["allowed_actions"]
    with Session(a.db) as db:
        assert db.get(Submission, UUID(result["submission_id"])).inputs == data
        assert db.scalar(select(CloseManifestEntry.submission_id)) == UUID(result["submission_id"])


@pytest.mark.parametrize("api", [1], indirect=True)
@pytest.mark.parametrize("missing", [True, False])
def test_unavailable_recording(api, tmp_path, missing):
    complete(api, tmp_path)
    info, resource, store = api.flow.upload
    path = store.path(resource.storage_ref, info.sha256)
    if missing:
        path.unlink()
    else:
        path.write_bytes(bytes(info.byte_length))
    assert finish(api).status_code == 409
    state = api.state()
    assert state["dialogue"]["error"] == "RECORDING_UNAVAILABLE"
    assert state["allowed_actions"] == ["REDO_ATTEMPT"] and state["attempt_status"] == "OPEN"


@pytest.mark.parametrize("api", [1], indirect=True)
@pytest.mark.parametrize("fault", ["absent", "recording_id", "sha256", "text", "source"])
def test_bad_evidence(api, fault):
    a = api
    r = upload(a)
    with Session(a.db) as db, db.begin():
        repo = a.repo(db)
        answer = repo.load().state.current.answer
        evidence = {
            "recording_id": r["recording_id"],
            "sha256": answer.audio.sha256,
            "result": {"payload": {"status": "TEXT", "text": "actual"}},
        }
        if fault == "absent":
            evidence = None
        elif fault == "source":
            evidence["result"]["payload"]["audio_evidence"] = {
                "recording_id": str(uuid4()),
                "original_sha256": answer.audio.sha256,
            }
        elif fault == "text":
            evidence["result"]["payload"]["text"] = "other"
        else:
            evidence[fault] = str(uuid4())
        repo.recognized(
            repo.operation(),
            answer.recording_id,
            Recognition(uuid4(), "TRANSCRIBED", "actual"),
            evidence=evidence,
        )
    assert a.state()["allowed_actions"] == ["REDO_ATTEMPT"]
    assert finish(a).status_code == 409
    assert not a.state()["submission_exists"]


def race(*commands):
    barrier = Barrier(len(commands))

    def run(command):
        barrier.wait(10)
        return command()

    with ThreadPoolExecutor() as pool:
        return list(pool.map(run, commands))


@pytest.mark.parametrize("api", [1], indirect=True)
@pytest.mark.parametrize("other", ["finish", "different", "close", "redo"])
def test_concurrent_finish(api, tmp_path, other):
    a = api
    complete(a, tmp_path)

    def compete():
        if other == "close":
            return close(a)
        if other == "redo":
            return a.client.post(
                a.url + "/redo",
                headers=a.headers,
                json={"expected_attempt_id": a.aid, "redo_request_id": "redo"},
            )
        return finish(a, other)

    left, right = race(lambda: finish(a), compete)
    if other == "redo":
        assert right.status_code == 200 and left.status_code in (200, 409)
        assert a.state()["attempt_id"] != a.aid and not a.state()["submission_exists"]
        assert close(a).status_code == 409
    elif other == "close":
        assert left.status_code == 200 and right.status_code in (200, 409)
        assert close(a).status_code == 200
    elif other == "finish":
        assert left.status_code == right.status_code == 200 and left.json() == right.json()
    else:
        assert sorted([left.status_code, right.status_code]) == [200, 409]
    with Session(a.db) as db:
        sealed = other != "redo" or left.status_code == 200
        assert len(db.scalars(select(Submission)).all()) == int(sealed)
        assert db.get(Attempt, UUID(a.aid)).status == ("SEALED" if sealed else "ABANDONED")


def test_redo_excludes_old_submission(api, tmp_path):
    a = api
    complete(a, tmp_path)
    old = finish(a).json()
    fresh = a.redo()
    assert finish(a).json() == old
    assert close(a).status_code == 409
    a.aid = fresh["attempt_id"]
    complete(a, tmp_path)
    assert finish(a).status_code == 409
    new = finish(a, "new").json()
    assert close(a).status_code == 200
    with Session(a.db) as db:
        assert db.scalar(select(CloseManifestEntry.submission_id)) == UUID(new["submission_id"])
        assert db.get(Submission, UUID(old["submission_id"]))


def test_intents_and_rollback(monkeypatch, request, tmp_path):
    plugin = TestPlugin()
    requirements = [
        {"source": name, "version": "1", "parameters": {}} for name in ("test-first", "test-second")
    ]
    plugin.evaluation_requirements["dialogue"] = tuple(requirements)
    reg = Registry(
        [plugin],
        [
            EvaluationContract(r["source"], "1", frozenset({"dialogue"}), lambda p: p == {})
            for r in requirements
        ],
    )
    monkeypatch.setattr("test_dialogue_store.registry", lambda: reg)
    monkeypatch.setattr("test_dialogue_http.registry", lambda: reg)
    a = request.getfixturevalue("api")
    complete(a, tmp_path)

    def interrupt(session, ctx):
        if any(isinstance(item, EvaluationIntent) for item in session.new):
            raise RuntimeError("interrupt sealing")

    event.listen(Session, "after_flush", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupt sealing"):
            finish(a)
    finally:
        event.remove(Session, "after_flush", interrupt)
    with Session(a.db) as db:
        assert db.get(Attempt, UUID(a.aid)).status == "OPEN"
        assert db.scalar(select(Submission)) is None
        assert db.scalar(select(EvaluationIntent)) is None
    accepted = finish(a).json()
    assert finish(a).json() == accepted
    with Session(a.db) as db:
        row = db.get(Submission, UUID(accepted["submission_id"]))
        entry = UUID(row.inputs["paper_entry_id"])
        plan = db.get(EvaluationPlan, entry)
        assert plan.requirements == requirements
        intents = db.scalars(
            select(EvaluationIntent).order_by(EvaluationIntent.requirement_index)
        ).all()
        assert [i.requirement_index for i in intents] == [0, 1]
        assert all(
            i.submission_id == row.submission_id
            and i.paper_entry_id == entry
            and i.scheduled_at is None
            for i in intents
        )
