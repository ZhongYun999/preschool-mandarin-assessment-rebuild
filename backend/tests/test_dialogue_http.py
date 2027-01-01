"""Session-authorized Dialogue. Model results enter through the transaction port only."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_assessment_http import access, issue
from test_assessment_session import create
from test_dialogue_store import NEXT, QUESTION, SILENT, Flow
from test_publication import registry
from test_qa_http import wav

from app.api.assessment_repetition import get_recording_store
from app.api.teacher_api import get_audio_store
from app.main import app
from app.sessions.assessment_session import AssessmentSession, Attempt, SessionTask, ordered_tasks
from app.task_types.dialogue_assessment import project
from app.task_types.dialogue_models import DialogueTurn
from app.task_types.dialogue_store import DialogueStore

pytest_plugins = ("test_teacher_api",)


class Api:
    def __init__(self, db, client, flow, *, scope="trusted-caller"):
        self.db = db
        self.client = client
        self.flow = flow
        with Session(db) as s, s.begin():
            paper = s.get(AssessmentSession, flow.task["session_id"]).paper_id
            self.sid = create(
                s,
                (paper, None, None, None, registry(), flow.audio),
                request=str(uuid4()),
                scope=scope,
            ).session_id
            self.tid = ordered_tasks(s, self.sid)[0].session_task_id
        self.headers = access(issue(client, self.sid))
        self.root = f"/assessment/sessions/{self.sid}"
        self.url = f"{self.root}/tasks/{self.tid}"
        self.aid = self.post("/attempt")["attempt_id"]
        self.turn = self.state()["dialogue"]["turn_id"]

    def repo(self, s):
        return DialogueStore(
            s,
            session_id=self.sid,
            session_task_id=self.tid,
            attempt_id=UUID(self.aid),
            automatic_retries=1,
        )

    def state(self):
        response = self.client.get(self.root, headers=self.headers)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        return response.json()["tasks"][0]

    def post(self, path, code=200, **body):
        r = self.client.post(self.url + path, headers=self.headers, json=body)
        assert r.status_code == code, r.text
        return r.json()

    def play(self, req="play", kind="INITIAL_PROMPT", code=200, **kwargs):
        return self.post(
            "/playbacks",
            code,
            attempt_id=self.aid,
            turn_id=self.turn,
            request_id=req,
            kind=kind,
            **kwargs,
        )

    def finish(self, p, completed=True, code=200):
        return self.post(
            f"/playbacks/{p['playback_id']}/finish", code, attempt_id=self.aid, completed=completed
        )

    def record(self, req="record", code=200):
        return self.post(
            "/recordings", code, attempt_id=self.aid, turn_id=self.turn, request_id=req
        )

    def cancel(self, r, code=200):
        return self.post(f"/recordings/{r['recording_id']}/cancel", code, attempt_id=self.aid)

    def upload(self, r, body=None):
        return self.client.post(
            self.url + f"/recordings/{r['recording_id']}/content",
            headers={**self.headers, "X-Attempt-Id": self.aid, "Content-Type": "audio/wav"},
            content=wav() if body is None else body,
        )

    def redo(self, req="redo"):
        return self.post("/redo", redo_request_id=req, expected_attempt_id=self.aid)


@pytest.fixture
def api(db, client, bank, tmp_path, request):
    flow = Flow(db, bank, tmp_path, getattr(request, "param", 2))
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    app.dependency_overrides[get_recording_store] = lambda: flow.upload[-1]
    return Api(db, client, flow)


@pytest.mark.parametrize("api", [1, 3], indirect=True)
def test_http_rounds(api, monkeypatch):
    a = api
    content = a.client.get(a.url + "/content", headers=a.headers).json()
    assert content["prompt_text"] == QUESTION and content["target_rounds"] == a.flow.target
    assert a.post("/attempt")["attempt_id"] == a.aid
    assert a.client.get(a.root).status_code == 401
    wrong = access(issue(a.client, a.flow.task["session_id"]))
    assert a.client.get(a.root, headers=wrong).status_code == 401
    for i in range(a.flow.target):
        state = a.state()
        d = state["dialogue"]
        assert d["current_round"] == i + 1 and d["completed_rounds"] == i
        assert state["guide_complete"]
        a.play("forbidden-guide", "GUIDE", 409)
        assert d["checkpoint"] == "Q" and not state["initial_prompt_complete"]
        assert d["question"] == ("again?" if i else QUESTION)
        assert d["source"] == ("LLM" if i else "PRESET")
        assert "scope" not in str(state) and "storage_ref" not in str(state)
        a.record(code=409)
        a.turn = d["turn_id"]
        url = d["audio_url"]
        assert a.client.get(url, headers=a.headers).status_code == 200
        assert a.client.get(url, headers=wrong).status_code == 401
        if i:
            for part in (a.aid, a.turn, d["audio_id"]):
                assert (
                    a.client.get(url.replace(part, str(uuid4())), headers=a.headers).status_code
                    == 404
                )
        playing = a.play(str(i))
        assert playing["audio_url"] == url
        assert a.state()["playback_in_progress"]
        a.finish(playing)
        assert a.state()["dialogue"]["checkpoint"] == "P"
        r = a.record(str(i))
        assert "UPLOAD_RECORDING" in a.state()["allowed_actions"]
        assert a.upload(r, b"not audio").status_code == 422
        saved = a.upload(r)
        assert saved.status_code == 200, saved.text
        assert a.upload(r).json() == saved.json()
        assert a.upload(r, b"changed").status_code == 409
        a.cancel(r, 409)
        d = a.state()["dialogue"]
        assert d["phase"] == "PROCESSING_ASR" and d["checkpoint"] == "A"
        with Session(a.db) as s, s.begin():
            repo = a.repo(s)
            actual = repo.load().state
            assert actual.current.turn_id == UUID(a.turn)
            llm = repo.recognized(actual.operation, UUID(r["recording_id"]), SILENT)
        if i + 1 < a.flow.target:
            assert a.state()["dialogue"]["checkpoint"] == "B"
            with Session(a.db) as s, s.begin():
                tts = a.repo(s).generated(llm.operation, NEXT)
            assert a.state()["dialogue"]["audio_url"] is None
            with Session(a.db) as s, s.begin():
                a.repo(s).synthesized(tts.operation, a.flow.questions, a.flow.audio)

    def forbidden(*args, **kwargs):
        pytest.fail("query read recording")

    monkeypatch.setattr(a.flow.upload[-1], "verify", forbidden)
    monkeypatch.setattr(a.flow.upload[-1], "read", forbidden)
    state = a.state()
    assert state == a.state()
    assert state["allowed_actions"] == ["REDO_ATTEMPT"]
    assert state["dialogue"]["phase"] == "READY_TO_FINISH"
    assert len(state["saved_recording_ids"]) == a.flow.target
    assert state["dialogue"]["accepted_recording_id"] == r["recording_id"]
    # Direct Store injection above lacks Worker evidence. Never offer submission.
    assert state["dialogue"]["error"] == "DIALOGUE_EVIDENCE_UNAVAILABLE"
    # Exercise the sealed projection without mutating the authoritative attempt.
    with Session(a.db) as s, s.begin():
        s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        task = s.get(SessionTask, a.tid)
        attempt = s.get(Attempt, UUID(a.aid))
        s.expunge(attempt)
        attempt.status = "SEALED"
        for status, expected in (("IN_PROGRESS", ["REDO_ATTEMPT"]), ("INPUT_CLOSED", [])):
            actions, d = project(
                a.repo(s), task, attempt, status, a.flow.audio, a.flow.upload[-1], None
            )
            assert actions == expected
            assert d["completed_rounds"] == a.flow.target

    a.redo()
    if a.flow.target > 1:
        assert a.client.get(url, headers=a.headers).status_code == 404
    assert a.client.get(saved.json()["content_url"], headers=a.headers).status_code == 404


def test_retransmissions_and_recovery(api):
    a = api
    first = a.play()
    assert a.play() == first
    a.record(code=409)
    assert a.finish(first, False) == a.finish(first, False)
    assert "RETRY_PLAYBACK" in a.state()["allowed_actions"]
    retry = a.play("retry", "TECHNICAL_RETRY", retry_of_id=first["playback_id"])
    assert a.play("retry", "TECHNICAL_RETRY", retry_of_id=first["playback_id"]) == retry
    a.finish(retry, False)
    retry2 = a.play("retry2", "TECHNICAL_RETRY", retry_of_id=retry["playback_id"])
    a.finish(first, True, 409)
    assert a.finish(retry2) == a.finish(retry2)
    replay = a.play("r", "USER_REPLAY")
    a.finish(replay, False)
    a.play("bad", "TECHNICAL_RETRY", 409, retry_of_id=replay["playback_id"])
    new = a.play("new", "USER_REPLAY")
    old = a.play("r", "USER_REPLAY")
    assert old["status"] == "FAILED" and old["playback_id"] == replay["playback_id"]
    assert a.state()["dialogue"]["operation"]["media_id"] == new["playback_id"]
    a.finish(new)
    a.finish(new)
    assert a.state()["dialogue"]["replay_count"] == 1
    r = a.record()
    a.cancel(r)
    fresh = a.record("fresh")
    assert a.record() == a.cancel(r)
    assert a.record()["recording_id"] == r["recording_id"]
    assert a.state()["dialogue"]["operation"]["media_id"] == fresh["recording_id"]
    assert a.upload(r).status_code == 409
    assert a.upload(fresh).status_code == 200
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        token = repo.load().state.operation
        repo.failed(token, "secret diagnostic")
    state = a.state()
    assert "secret" not in str(state)
    assert "RETRY_DIALOGUE_STEP" in state["allowed_actions"]
    request = {
        "attempt_id": a.aid,
        "turn_id": a.turn,
        "step": token.step,
        "generation": token.generation,
    }
    assert a.post("/dialogue/retry", **request) == a.post("/dialogue/retry", **request)
    assert a.state()["dialogue"]["phase"] == "PROCESSING_ASR"
    result = a.redo()
    assert a.redo() == result
    a.finish(new, True, 409)
    assert a.upload(fresh).status_code == 409
    assert a.state()["dialogue"]["turn_id"] != a.turn
    with Session(a.db) as s:
        assert (
            len(
                s.scalars(
                    select(DialogueTurn).where(
                        DialogueTurn.attempt_id == UUID(result["attempt_id"])
                    )
                ).all()
            )
            == 1
        )


@pytest.mark.parametrize("cancel", [True, False])
def test_slow_upload_loses_to_cancel_or_redo(api, monkeypatch, cancel):
    a = api
    a.finish(a.play())
    r = a.record()
    waiting = Event()
    release = Event()
    store = a.flow.upload[-1]
    commit = store.commit

    def delayed(*args):
        waiting.set()
        assert release.wait(10)
        return commit(*args)

    monkeypatch.setattr(store, "commit", delayed)
    with ThreadPoolExecutor() as pool:
        future = pool.submit(a.upload, r)
        try:
            assert waiting.wait(10)
            if cancel:
                a.cancel(r)
                a.record("new")
            else:
                a.redo()
        finally:
            release.set()
        assert future.result().status_code == 409
    assert not a.state()["saved_recording_ids"]


def test_concurrent_replay_and_recording(api):
    a = api
    a.finish(a.play())
    barrier = Barrier(2)

    def request(play):
        barrier.wait(timeout=10)
        body = {"attempt_id": a.aid, "request_id": "race", "turn_id": a.turn}
        if play:
            body["kind"] = "USER_REPLAY"
        return a.client.post(
            a.url + ("/playbacks" if play else "/recordings"), headers=a.headers, json=body
        ).status_code

    with ThreadPoolExecutor() as pool:
        assert sorted(pool.map(request, [True, False])) == [200, 409]
    state = a.state()
    assert state["recording_in_progress"] != state["playback_in_progress"]


def test_dynamic_audio_failure_and_stale_recovery(api):
    a = api
    a.finish(a.play())
    answer = a.record()
    assert a.upload(answer).status_code == 200
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        llm = repo.recognized(repo.load().state.operation, UUID(answer["recording_id"]), SILENT)
        tts = repo.generated(llm.operation, NEXT)
        automatic = repo.failed(tts.operation, "timeout")
        assert automatic.operation.retries_left == 0
    assert a.state() == a.state()
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        assert repo.load().state == automatic
        stopped = repo.failed(automatic.operation, "timeout")
    prior = a.turn
    a.turn = str(stopped.current.turn_id)
    assert a.state()["dialogue"]["previous_turn_id"] == prior
    retry = {
        "attempt_id": a.aid,
        "turn_id": a.turn,
        "step": stopped.operation.step,
        "generation": stopped.operation.generation,
    }
    a.post("/dialogue/retry", 409, **{**retry, "turn_id": prior})
    a.post("/dialogue/retry", **retry)
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        repo.synthesized(repo.load().state.operation, a.flow.questions, a.flow.audio)
    a.post("/dialogue/retry", 409, **retry)
    a.post(
        "/playbacks",
        409,
        attempt_id=a.aid,
        turn_id=prior,
        kind="INITIAL_PROMPT",
        request_id="stale",
    )
    url = a.state()["dialogue"]["audio_url"]
    path = a.flow.audio.root / a.flow.questions.storage_ref
    path.write_bytes(b"broken")
    state = a.state()
    assert state["dialogue"]["error"] == "AUDIO_UNAVAILABLE"
    assert not state["dialogue"]["audio_url"] and state["allowed_actions"] == ["REDO_ATTEMPT"]
    assert a.client.get(url, headers=a.headers).status_code == 404
    a.play("dynamic", code=409)
    path.write_bytes(wav())
    playing = a.play("dynamic")
    a.finish(playing, False)
    retry = a.play("fixed", "TECHNICAL_RETRY", retry_of_id=playing["playback_id"])
    assert retry["audio_url"] == url
    a.finish(retry)
    assert a.state()["dialogue"]["checkpoint"] == "P"


def test_redo_atomicity_and_historical_identity(api, monkeypatch):
    a = api
    old = a.aid

    def fail(*args):
        raise ValueError("initialization failure")

    with monkeypatch.context() as mp:
        mp.setattr(DialogueStore, "initialize", fail)
        a.post("/redo", 409, expected_attempt_id=old, redo_request_id="failed")
    with Session(a.db) as s:
        assert s.get(SessionTask, a.tid).current_attempt_id == UUID(old)
        assert s.get(Attempt, UUID(old)).status == "OPEN"
        assert len(s.scalars(select(Attempt).where(Attempt.session_task_id == a.tid)).all()) == 1
    one = a.redo()
    a.aid = one["attempt_id"]
    two = a.redo("again")
    historical = a.post("/redo", expected_attempt_id=old, redo_request_id="redo")
    assert historical["attempt_id"] == one["attempt_id"]
    assert historical["current_attempt_id"] == two["attempt_id"]
    assert a.state()["dialogue"]["attempt_id"] == two["attempt_id"]


def test_redo_races_playback(api):
    a = api
    playing = a.play()
    barrier = Barrier(2)

    def run(redo):
        barrier.wait(timeout=10)
        if redo:
            return a.redo()
        return a.client.post(
            a.url + "/playbacks/" + playing["playback_id"] + "/finish",
            headers=a.headers,
            json={"attempt_id": a.aid, "completed": True},
        )

    with ThreadPoolExecutor() as pool:
        redo, receipt = pool.map(run, [True, False])
    assert receipt.status_code in (200, 409)
    d = a.state()["dialogue"]
    assert d["attempt_id"] == redo["attempt_id"] and d["checkpoint"] == "Q"
    assert d["operation"] is None and d["replay_count"] == 0


def test_unknown_playback_and_cancelled_upload_cannot_change_checkpoint(api):
    a = api
    first = a.play()
    assert a.state()["dialogue"]["operation"]["media_id"] == first["playback_id"]
    a.finish(first)
    stale = a.record()
    a.cancel(stale)
    current = a.record("new")
    assert a.state()["dialogue"]["operation"]["media_id"] == current["recording_id"]
    assert a.upload(stale).status_code == 409
    a.post("/recordings", 409, attempt_id=a.aid, request_id="record", turn_id=str(uuid4()))
    assert a.state()["dialogue"]["operation"]["media_id"] == current["recording_id"]
    a.cancel(current)
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        recording = repo.record(UUID(a.turn), "recover")
        saving = repo.stop(recording.operation)
        automatic = repo.failed(saving.operation, "upload failed")
        assert automatic.operation.retries_left == 0 and not automatic.operation.stopped
        stopped = repo.failed(automatic.operation, "upload failed")
    assert set(a.state()["allowed_actions"]) == {
        "CANCEL_RECORDING",
        "RETRY_DIALOGUE_STEP",
        "REDO_ATTEMPT",
    }
    op = stopped.operation
    a.post(
        "/dialogue/retry",
        attempt_id=a.aid,
        turn_id=a.turn,
        step=op.step,
        generation=op.generation,
        media_id=str(op.media_id),
    )
    assert a.upload({"recording_id": str(op.media_id)}).status_code == 200
    assert a.state()["dialogue"]["checkpoint"] == "A"


GUIDE = "Listen to the questions first."


@pytest.fixture
def guided(db, bank, tmp_path, client):
    flow = Flow(db, bank, tmp_path, 2, guide=GUIDE)
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    app.dependency_overrides[get_recording_store] = lambda: flow.upload[-1]
    return Api(db, client, flow)


def test_required_guide_is_independent_of_questions(guided):
    a = guided
    content = a.client.get(a.url + "/content", headers=a.headers).json()
    initial = a.state()
    assert initial["guide_complete"] is False
    assert initial["allowed_actions"] == ["START_GUIDE", "REDO_ATTEMPT"]
    assert initial["dialogue"]["question"] == QUESTION
    assert initial["dialogue"]["audio_url"] == content["audio"]["guide"]
    a.play(code=409)
    a.record(code=409)
    a.play("early", "USER_REPLAY", 409)
    guide = a.play("guide", "GUIDE")
    assert guide == a.play("guide", "GUIDE")
    assert guide["audio_url"] == content["audio"]["guide"]
    assert a.state()["playback_in_progress"]
    a.play("busy", code=409)
    a.record(code=409)
    a.finish(guide, False)
    assert not a.state()["guide_complete"]
    assert "RETRY_PLAYBACK" in a.state()["allowed_actions"]
    a.play("repeat", "GUIDE", 409)
    a.play(code=409)
    recovered = a.play("recover", "TECHNICAL_RETRY", retry_of_id=guide["playback_id"])
    assert recovered == a.play("recover", "TECHNICAL_RETRY", retry_of_id=guide["playback_id"])
    assert recovered["audio_id"] == guide["audio_id"]
    a.finish(guide, True, 409)
    assert a.finish(recovered) == a.finish(recovered)
    state = a.state()
    assert state == a.state() and state["guide_complete"]
    assert not state["initial_prompt_complete"]
    assert state["dialogue"]["initial_playback_id"] is None
    assert state["allowed_actions"] == ["START_INITIAL_PROMPT", "REDO_ATTEMPT"]
    a.record(code=409)
    a.play("again", "GUIDE", 409)
    first = a.play()
    assert first["audio_url"] == content["audio"]["prompt"]
    assert a.state()["dialogue"]["operation"]["generation"] == 0
    a.finish(first, False)
    assert a.state()["guide_complete"]
    a.play("wrong", "TECHNICAL_RETRY", 409, retry_of_id=guide["playback_id"])
    fixed = a.play("retry", "TECHNICAL_RETRY", retry_of_id=first["playback_id"])
    assert fixed["audio_id"] == first["audio_id"] != guide["audio_id"]
    a.finish(fixed)
    assert a.state()["dialogue"]["replay_count"] == 0
    replay = a.play("replay", "USER_REPLAY")
    assert replay["audio_id"] == first["audio_id"]
    a.finish(replay)
    r = a.record()
    assert a.upload(r).status_code == 200
    with Session(a.db) as s, s.begin():
        repo = a.repo(s)
        handler = repo.load()
        assert handler.state.replay_count == 1
        llm = repo.recognized(handler.state.operation, UUID(r["recording_id"]), SILENT)
        context = repo.load().followup_input(llm.operation, system_prompt="live")
        assert [x["question"] for x in context["history"]] == [QUESTION]
        assert GUIDE not in str(context)
        tts = repo.generated(llm.operation, NEXT)
        repo.synthesized(tts.operation, a.flow.questions, a.flow.audio)
    second = a.state()
    a.turn = second["dialogue"]["turn_id"]
    assert second["guide_complete"] and second["dialogue"]["completed_rounds"] == 1
    assert second["allowed_actions"] == ["START_INITIAL_PROMPT", "REDO_ATTEMPT"]
    a.play("later", "GUIDE", 409)
    a.finish(a.play("second"))
    assert a.state()["dialogue"]["replay_count"] == 1
    fresh = a.redo()
    a.finish(recovered, True, 409)
    assert a.state()["allowed_actions"] == ["START_GUIDE", "REDO_ATTEMPT"]
    a.aid = fresh["attempt_id"]
    a.turn = a.state()["dialogue"]["turn_id"]
    a.play("wrong-attempt", "TECHNICAL_RETRY", 409, retry_of_id=guide["playback_id"])


def test_guide_database_guards(guided):
    a = guided
    content = a.client.get(a.url + "/content", headers=a.headers).json()["audio"]
    guide, prompt = (content[k].split("/")[-1] for k in ("guide", "prompt"))

    def rejected(kind, audio, retry=None):
        with pytest.raises(DBAPIError), a.db.begin() as conn:
            conn.execute(
                text("""INSERT INTO playbacks
               (playback_id,attempt_id,dialogue_turn_id,dialogue_sequence,request_id,kind,status,audio_id,retry_of_id)
               VALUES(gen_random_uuid(),:aid,:tid,100,'invalid',:kind,'STARTED',:audio,:retry)"""),
                {"aid": a.aid, "tid": a.turn, "kind": kind, "audio": audio, "retry": retry},
            )

    def reject_recording():
        with pytest.raises(DBAPIError, match="requires completed question"), a.db.begin() as conn:
            conn.execute(
                text("""INSERT INTO recordings
              (recording_id,attempt_id,dialogue_turn_id,request_id,status)
              VALUES(gen_random_uuid(),:aid,:tid,'early','STARTED')"""),
                {"aid": a.aid, "tid": a.turn},
            )

    reject_recording()
    rejected("INITIAL_PROMPT", prompt)
    rejected("GUIDE", prompt)
    rejected("USER_REPLAY", guide)
    failed = a.play("guide", "GUIDE")
    a.finish(failed, False)
    rejected("TECHNICAL_RETRY", prompt, failed["playback_id"])
    a.finish(a.play("retry", "TECHNICAL_RETRY", retry_of_id=failed["playback_id"]))
    reject_recording()
    rejected("GUIDE", guide)
    rejected("INITIAL_PROMPT", guide)


@pytest.mark.db_isolated
def test_guide_migration_does_not_invent_delivery(guided):
    a = guided
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with a.db.connect() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0030_dialogue")
        pid = uuid4()
        conn.execute(
            text("""INSERT INTO playbacks
            (playback_id,attempt_id,dialogue_turn_id,dialogue_sequence,request_id,kind,status,audio_id)
            SELECT :pid,:aid,:turn,1,'legacy','INITIAL_PROMPT','STARTED',f.audio_id
            FROM fixed_audio_requests f JOIN session_tasks t USING(paper_entry_id)
            WHERE t.session_task_id=:tid AND f.role='prompt' """),
            {"pid": pid, "aid": UUID(a.aid), "turn": UUID(a.turn), "tid": a.tid},
        )
        conn.execute(
            text("UPDATE playbacks SET status='COMPLETED' WHERE playback_id=:pid"), {"pid": pid}
        )
        conn.commit()
        command.upgrade(config, "head")
        conn.commit()
        state = a.state()
        assert state["dialogue"]["error"] == "DIALOGUE_FACTS_UNAVAILABLE"
        assert not state["guide_complete"] and state["allowed_actions"] == ["REDO_ATTEMPT"]
        a.record(code=409)
        assert conn.execute(text("SELECT playback_id,kind,status FROM playbacks")).all() == [
            (pid, "INITIAL_PROMPT", "COMPLETED")
        ]
        conn.commit()
        a.aid = a.redo()["attempt_id"]
        a.turn = a.state()["dialogue"]["turn_id"]
        a.finish(a.play("new", "GUIDE"))
        with pytest.raises(DBAPIError, match="cannot discard dialogue guide history"):
            command.downgrade(config, "0030_dialogue")
        conn.rollback()
        assert a.state()["guide_complete"]


def test_guide_audio_integrity_is_scoped_to_active_delivery(
    db, bank, tmp_path, client, monkeypatch
):
    from test_fixed_audio import Synth

    from app.media.fixed_audio import AudioData, FixedAudio

    # The default fake synthesizer gives E and F identical content-addressed files.
    synthesize = Synth.synthesize

    def distinct(self, source_text, config):
        result = synthesize(self, source_text, config)
        if source_text == GUIDE:
            return AudioData(result.data[:-1] + bytes([result.data[-1] ^ 1]), result.media_type)
        return result

    monkeypatch.setattr(Synth, "synthesize", distinct)
    flow = Flow(db, bank, tmp_path, 2, guide=GUIDE)
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    a = Api(db, client, flow)
    with Session(a.db) as s, s.begin():
        state = a.repo(s).load().state
        path = a.flow.audio.root / s.get(FixedAudio, state.prompt.guide_audio_id).storage_ref
    original = path.read_bytes()
    guide = a.play("E", "GUIDE")
    path.write_bytes(b"bad audio")
    a.finish(guide, True, 409)
    a.finish(guide, False)
    assert a.state()["allowed_actions"] == ["REDO_ATTEMPT"]
    path.write_bytes(original)
    retry = a.play("retry", "TECHNICAL_RETRY", retry_of_id=guide["playback_id"])
    a.finish(retry)
    path.unlink()
    assert a.state()["guide_complete"]
    a.finish(a.play())
    assert a.state()["initial_prompt_complete"]
