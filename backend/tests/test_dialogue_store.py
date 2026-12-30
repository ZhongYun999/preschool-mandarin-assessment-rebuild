"""Round trips through real, separate PostgreSQL transactions."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from test_assessment_session import create
from test_fixed_audio import Synth
from test_paper import draft
from test_publication import TEST_AUDIO_CONFIG, choose, registry
from test_qa_http import wav
from test_taskbank import CONTENT, write

from app.media.audio_inspection import AudioTools, inspect_audio
from app.media.fixed_audio import AudioStore, prepare_audio
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.papers.paper import add_entry
from app.papers.publication import publish
from app.sessions.assessment_session import ordered_tasks, redo_attempt, start_attempt
from app.sessions.submission import Playback, effective_replay_ids, finish_playback
from app.task_types.dialogue import Access, DialogueHandler, Recognition, Step
from app.task_types.dialogue_models import DialogueTurn
from app.task_types.dialogue_store import DialogueStore, Resource

NEXT = '{"next_question":"again?"}'
SILENT = Recognition(uuid4(), "NO_RECOGNIZED_SPEECH", None, "verified")
QUESTION = "First? Full prompt!"


class Flow:
    def __init__(self, db, bank, tmp_path, target, guide=None):
        revision = write(
            db,
            bank,
            replace(
                CONTENT,
                task_type="dialogue",
                guide_text=guide,
                target_rounds=target,
                prompt_text=QUESTION,
                ai_followup_scope="scope",
            ),
        )
        paper = draft(db, bank)
        reg = registry()
        with Session(db) as s, s.begin():
            add_entry(s, paper_id=paper, expected_version=0, task_id=revision.task_id, position=1)
        choose(db, paper, reg, 1)
        with Session(db) as s, s.begin():
            publish(
                s, paper_id=paper, expected_version=2, registry=reg, audio_config=TEST_AUDIO_CONFIG
            )
        self.audio = AudioStore(tmp_path / "questions")
        prepare_audio(db, paper, self.audio, Synth())
        self.db = db
        self.target = target
        with Session(db) as s, s.begin():
            sid = create(s, (paper, None, None, None, reg, self.audio)).session_id
            tid = ordered_tasks(s, sid)[0].session_task_id
            self.task = {"session_id": sid, "session_task_id": tid}
            self.aid = start_attempt(s, **self.task).attempt_id
        self.questions = Resource(*self.audio.put(wav()), "audio/wav")
        store = RecordingStore(tmp_path / "answers")
        file, path = store.staging_file()
        with file:
            file.write(wav())
        info = inspect_audio(path, AudioTools())
        ref = store.commit(path, info.sha256)
        self.upload = (info, Resource(ref, info.sha256, "audio/wav"), store)
        self.state = self.run("initialize")

    def repo(self, s, retries=0):
        return DialogueStore(s, **self.task, attempt_id=self.aid, automatic_retries=retries)

    def run(self, method, *args, retries=0, **kwargs):
        with Session(self.db) as s, s.begin():
            result = getattr(self.repo(s, retries), method)(*args, **kwargs)
        with Session(self.db) as s, s.begin():
            actual = self.repo(s, 9).load()
            assert actual.state == result
            assert (
                actual.allowed_actions
                == DialogueHandler(
                    result, Access("IN_PROGRESS", self.aid, "OPEN"), automatic_retries=retries
                ).allowed_actions
            )
        self.state = result
        return result

    def play(self, replay=False, request=None, **kw):
        return self.run(
            "play",
            self.state.current.turn_id,
            request or str(uuid4()),
            replay=replay,
            store=self.audio,
            **kw,
        )

    def deliver(self):
        return self.run("delivered", self.state.operation, self.audio)

    def saving(self):
        self.run("record", self.state.current.turn_id, str(uuid4()))
        return self.run("stop", self.state.operation)

    def answer(self):
        return self.run("saved", self.saving().operation, *self.upload)

    def recognize(self, result=SILENT):
        return self.run(
            "recognized", self.state.operation, self.state.current.answer.recording_id, result
        )


@pytest.fixture
def flow(db, bank, tmp_path, request):
    return Flow(db, bank, tmp_path, getattr(request, "param", 2))


@pytest.mark.parametrize("flow", [1, 3], indirect=True)
def test_round_trip(flow):
    f = flow
    assert f.state.current.question == QUESTION
    assert f.state.prompt.target_rounds == f.target
    assert f.run("initialize") == f.state
    for index in range(f.target):
        playing = f.play()
        waiting = f.deliver()
        assert waiting.phase == "WAITING_ANSWER"
        assert f.run("delivered", playing.operation, f.audio) == waiting
        replay = f.play(True)
        assert f.deliver().replay_count == index + 1
        assert f.run("delivered", replay.operation, f.audio).replay_count == index + 1
        f.answer()
        f.recognize(Recognition(uuid4(), "TRANSCRIBED", str(index)))
        if index + 1 < f.target:
            token = f.state.operation
            with Session(f.db) as s, s.begin():
                context = f.repo(s).load().followup_input(token, system_prompt="live")
                assert context["ai_followup_scope"] == "scope"
                assert len(context["history"]) == index + 1
            tts = f.run("generated", token, NEXT)
            assert f.run("generated", token, '{"next_question":"wrong"}') == tts
            f.run("synthesized", tts.operation, f.questions, f.audio)
    with Session(f.db) as s, s.begin():
        handler = f.repo(s).load()
        assert handler.allowed_actions == {"finish", "restart"}
        turns = handler.request_finish(f.aid).turns
        assert len({t.audio_id for t in turns}) == f.target
        assert len({t.answer.recording_id for t in turns}) == f.target
        assert len({t.answer.audio.sha256 for t in turns}) == 1
        assert [t.answer.recognition.transcript for t in turns] == list(map(str, range(f.target)))
        assert set(effective_replay_ids(s, f.aid)) == {t.replays[0] for t in turns}


def test_recovery(flow):
    f = flow
    first = f.play(request="first", retries=1)
    assert f.play(request="first") == first
    auto = f.run("failed", first.operation, "timeout", store=f.audio)
    assert auto.operation.generation == 1 and auto.operation.retries_left == 0
    error = f.run("failed", auto.operation, "timeout")
    f.run("retry", error.operation, store=f.audio)
    with pytest.raises(ValueError):
        f.run("delivered", first.operation, f.audio)
    waiting = f.deliver()
    replay = f.play(True, "replay")
    assert f.run("failed", replay.operation, "timeout") == waiting
    assert f.play(True, "replay") == waiting
    f.play(True)
    with pytest.raises(ValueError):
        f.run("delivered", replay.operation, f.audio)
    assert f.deliver().replay_count == 1
    old = f.saving()
    f.run("release_lost_recording", old.operation)
    fresh = f.saving()
    with pytest.raises(ValueError):
        f.run("saved", old.operation, *f.upload)
    with Session(f.db) as s:
        assert s.get(Recording, old.operation.media_id).status == "CANCELLED"
        assert s.get(Playback, replay.operation.media_id).status == "FAILED"
    failed = f.run("failed", fresh.operation, "upload")
    resumed = f.run("retry", failed.operation)
    assert resumed.operation.media_id == fresh.operation.media_id
    asr = f.run("saved", resumed.operation, *f.upload, retries=1)
    assert f.run("saved", resumed.operation, *f.upload) == asr
    with pytest.raises(ValueError):
        f.run("release_lost_recording", resumed.operation)
    auto = f.run("failed", asr.operation, "network")
    error = f.run("failed", auto.operation, "network")
    assert error.current.answer.recognition is None
    assert error.phase == "RECOVERABLE_ERROR"
    f.run("retry", error.operation)
    with pytest.raises(ValueError):
        f.run("recognized", asr.operation, asr.current.answer.recording_id, SILENT)
    llm = f.recognize()
    assert llm.operation.step == Step.ADVANCE
    bad = f.run("generated", llm.operation, "{}")
    resumed = f.run("retry", bad.operation)
    tts = f.run("generated", resumed.operation, NEXT)
    failed = f.run("failed", tts.operation, "timeout")
    resumed = f.run("retry", failed.operation)
    with pytest.raises(ValueError):
        f.run("synthesized", tts.operation, f.questions, f.audio)
    ready = f.run("synthesized", resumed.operation, f.questions, f.audio)
    assert ready.current.question == tts.current.question == "again?"
    assert ready.current.initial is None
    assert ready.turns[0].answer.recognition == SILENT
    f.play()
    assert f.deliver().current_round == 2


def race(f, *commands):
    barrier = Barrier(len(commands))

    def execute(command):
        method, *args = command
        with Session(f.db) as s, s.begin():
            repo = f.repo(s)
            barrier.wait(timeout=10)
            return getattr(repo, method)(*args)

    with ThreadPoolExecutor(max_workers=len(commands)) as pool:
        return list(pool.map(execute, commands))


def test_concurrent_generation_and_redo(flow):
    f = flow
    f.play()
    f.deliver()
    f.answer()
    llm = f.recognize()
    with pytest.raises(RuntimeError), Session(f.db) as s, s.begin():
        f.repo(s).generated(llm.operation, NEXT)
        raise RuntimeError("rollback")
    with Session(f.db) as s, s.begin():
        assert f.repo(s).load().state == llm
    a, b = race(
        f,
        ("generated", llm.operation, NEXT),
        ("generated", llm.operation, '{"next_question":"other"}'),
    )
    assert a == b and a.current_round == 2
    with Session(f.db) as s, s.begin():
        assert f.repo(s).load().state == a
        assert len(s.scalars(select(DialogueTurn)).all()) == 2
        fresh = redo_attempt(
            s, **f.task, redo_request_id="redo", expected_attempt_id=f.aid
        ).attempt_id
    with pytest.raises(ValueError, match="not current"):
        f.run("synthesized", a.operation, f.questions, f.audio)
    f.aid = fresh
    initial = f.run("initialize")
    assert initial.current.question == QUESTION and not initial.current.initial
    with pytest.raises(ValueError):
        f.run("generated", llm.operation, NEXT)
    with Session(f.db) as s:
        assert s.get(DialogueTurn, a.current.turn_id).question == a.current.question


def test_save_cancel_race_and_rollback(flow):
    f = flow
    f.play()
    f.deliver()
    saving = f.saving()
    token = saving.operation
    with pytest.raises(RuntimeError), Session(f.db) as s, s.begin():
        f.repo(s).saved(token, *f.upload)
        raise RuntimeError("rollback")
    with Session(f.db) as s, s.begin():
        assert f.repo(s).load().state == saving
        assert s.get(Recording, token.media_id).status == "STARTED"
    barrier = Barrier(2)

    def submit(cancel):
        try:
            with Session(f.db) as s, s.begin():
                barrier.wait(timeout=10)
                repo = f.repo(s)
                return (
                    repo.release_lost_recording(token) if cancel else repo.saved(token, *f.upload)
                )
        except ValueError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, [True, False]))
    assert results.count(None) == 1
    with Session(f.db) as s, s.begin():
        actual = f.repo(s).load().state
        assert actual in results
        status = s.get(Recording, token.media_id).status
        if results[0]:
            assert status == "CANCELLED" and actual.phase == "WAITING_ANSWER"
        else:
            assert status == "SAVED" and actual.current.answer.recording_id == token.media_id


@pytest.mark.parametrize("flow", [3], indirect=True)
def test_resource_and_history_guards(flow):
    f = flow
    for _ in range(2):
        f.play()
        f.deliver()
        f.answer()
        token = f.recognize().operation
        tts = f.run("generated", token, NEXT)
        with pytest.raises(ValueError):
            f.run("synthesized", tts.operation, replace(f.questions, sha256="0" * 64), f.audio)
        f.run("synthesized", tts.operation, f.questions, f.audio)
    playing = f.play(retries=1)
    first, second, last = playing.turns
    with pytest.raises(ValueError, match="turn transaction"), Session(f.db) as s, s.begin():
        finish_playback(
            s, **f.task, attempt_id=f.aid, playback_id=playing.operation.media_id, completed=True
        )
    for sql in (
        "UPDATE playbacks SET dialogue_turn_id=:second,dialogue_audio_id=:audio,status='COMPLETED' WHERE playback_id=:pid",
        "UPDATE dialogue_turns SET question='changed' WHERE turn_id=:last",
        "UPDATE recordings SET dialogue_turn_id=:last WHERE dialogue_turn_id=:first",
        "INSERT INTO playbacks (playback_id,attempt_id,request_id,kind,status,dialogue_turn_id,dialogue_sequence,dialogue_audio_id) VALUES(gen_random_uuid(),:aid,'cross','USER_REPLAY','STARTED',:last,2,:audio)",
        "INSERT INTO playbacks (playback_id,attempt_id,request_id,kind,status,dialogue_turn_id,dialogue_sequence,audio_id) VALUES(gen_random_uuid(),:aid,'fixed','INITIAL_PROMPT','STARTED',:last,2,:fixed)",
    ):
        with pytest.raises(DBAPIError), f.db.begin() as conn:
            conn.execute(
                text(sql),
                {
                    "pid": playing.operation.media_id,
                    "first": first.turn_id,
                    "second": second.turn_id,
                    "last": last.turn_id,
                    "audio": second.audio_id,
                    "aid": f.aid,
                    "fixed": first.audio_id,
                },
            )
    path = f.audio.root / f.questions.storage_ref
    path.write_bytes(b"corrupt")
    with pytest.raises(ValueError):
        f.deliver()
    with Session(f.db) as s, s.begin():
        assert f.repo(s).load().state == playing
    stopped = f.run("failed", playing.operation, "missing", store=f.audio)
    assert stopped.operation.stopped and stopped.current == playing.current
    path.write_bytes(wav())
    f.run("retry", f.state.operation, store=f.audio)
    assert f.deliver().current.audio_id == last.audio_id


@pytest.mark.db_isolated
def test_downgrade_protects_dialogue(flow):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    with flow.db.connect() as conn:
        config.attributes["connection"] = conn
        with pytest.raises(DBAPIError, match="preserve dialogue history"):
            command.downgrade(config, "0029_asr_diagnostics")
        conn.rollback()
        assert conn.scalar(text("SELECT count(*) FROM dialogue_turns")) == 1


def test_missing_checkpoint_is_reported_not_repaired(flow):
    f = flow
    token = f.play().operation
    f.run("failed", token, "timeout")
    with f.db.begin() as conn:
        conn.execute(text("DELETE FROM dialogue_operations WHERE attempt_id=:aid"), {"aid": f.aid})
    for method in ("load", "initialize"):
        with (
            pytest.raises(ValueError, match="Missing initial playback progress"),
            Session(f.db) as s,
            s.begin(),
        ):
            getattr(f.repo(s), method)()
    with Session(f.db) as s:
        assert s.get(Playback, token.media_id).status == "FAILED"
        assert s.scalar(text("SELECT count(*) FROM dialogue_operations")) == 0


def test_recording_binding_and_request_retransmission(flow):
    f = flow
    f.play()
    waiting = f.deliver()
    tid = waiting.current.turn_id
    busy = f.run("record", tid, "start")
    assert f.run("record", tid, "start") == busy
    assert f.run("release_lost_recording", busy.operation) == waiting
    assert f.run("record", tid, "start") == waiting
    with pytest.raises(DBAPIError, match="missing dialogue turn"), Session(f.db) as s, s.begin():
        s.add(Recording(attempt_id=f.aid, status="STARTED", request_id="missing"))
    f.answer()
    with pytest.raises(DBAPIError, match="uq_dialogue_answer"), Session(f.db) as s, s.begin():
        old = s.get(Recording, f.state.current.answer.recording_id)
        another = Recording(
            attempt_id=f.aid, dialogue_turn_id=tid, status="STARTED", request_id="duplicate"
        )
        s.add(another)
        s.flush()
        another.storage_ref = old.storage_ref
        another.media_type = old.media_type
        another.sha256 = old.sha256
        another.dialogue_inspection = old.dialogue_inspection
        another.status = "SAVED"
    with Session(f.db) as s, s.begin():
        assert f.repo(s).load().state == f.state
