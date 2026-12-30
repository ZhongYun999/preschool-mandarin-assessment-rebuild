"""Pure dialogue transitions. No database, provider or HTTP dependencies."""

import json
from dataclasses import replace
from uuid import uuid4

import pytest

from app.media.audio_inspection import AudioInfo
from app.task_types.dialogue import (
    Access,
    Dialogue,
    DialogueHandler,
    FrozenPrompt,
    Recognition,
    Step,
)

AUDIO = AudioInfo("wav", "pcm_s16le", 16000, 1, 16, 0.001, None, 76, "a" * 64)
QUESTION = "你喜欢什么？为什么？？"
NEXT = json.dumps({"next_question": QUESTION, "should_end": True})


def start(target=2):
    prompt = FrozenPrompt(uuid4(), uuid4(), QUESTION, uuid4(), target, "animals")
    return Dialogue.start(uuid4(), prompt)


def handler(state, retries=0, *, session="IN_PROGRESS", status="OPEN", current=None):
    return DialogueHandler(
        state, Access(session, current or state.attempt_id, status), automatic_retries=retries
    )


def play(state, replay=False):
    return handler(state).play(state.current.turn_id, replay=replay)


def deliver(state):
    return handler(state).delivered(state.operation)


def record(state):
    return handler(state).record(state.current.turn_id)


def stop(state, retries=0):
    return handler(state, retries).stop(state.operation)


def save(state, retries=0):
    return handler(state, retries).saved(state.operation, state.operation.media_id, AUDIO)


def recognize(state, result=None, retries=0):
    return handler(state, retries).recognized(
        state.operation,
        state.current.answer.recording_id,
        result or Recognition(uuid4(), "TRANSCRIBED", "真实回答"),
    )


def fail(state):
    return handler(state).failed(state.operation, "TIMEOUT")


def retry(state, retries=0):
    return handler(state, retries).retry(state.operation)


@pytest.mark.parametrize("target", [1, 2, 4, 6])
def test_serial_history_and_explicit_finish(target):
    state = start(target)
    prompt = state.prompt
    ids = []
    for index in range(target):
        turn = state.current
        assert len(state.turns) == index + 1
        assert turn.question == QUESTION
        assert turn.source == ("LLM" if index else "PRESET")
        if index == 0:
            assert turn.audio_id == prompt.audio_id
        assert state.completed_rounds == index
        assert state.phase == "QUESTION_READY"
        assert handler(state).allowed_actions == {"play", "restart"}
        playing = play(state)
        waiting = deliver(playing)
        assert waiting.current.initial == playing.operation.media_id
        assert handler(waiting).allowed_actions == {"record", "replay", "restart"}
        recording = record(waiting)
        assert handler(recording).allowed_actions == {"stop", "release_lost_recording", "restart"}
        saving = stop(recording)
        assert saving.current.answer is None
        saved = save(saving)
        assert saved.completed_rounds == index
        ids.append((turn.turn_id, recording.operation.media_id))
        for unfinished in (state, playing, waiting, recording, saving, saved):
            with pytest.raises(ValueError):
                handler(unfinished).request_finish(state.attempt_id)
        state = recognize(saved, Recognition(uuid4(), "TRANSCRIBED", str(index)))
        assert state.completed_rounds == index + 1
        if index + 1 == target:
            break
        token = state.operation
        context = handler(state).followup_input(token, system_prompt=str(index))
        assert context == {
            "system_prompt": str(index),
            "ai_followup_scope": "animals",
            "history": [
                {"question": QUESTION, "asr_text": str(i), "no_recognized_speech": False}
                for i in range(index + 1)
            ],
        }
        state = handler(state).generated(token, NEXT)
        assert state.current.advance.previous_turn_id == token.turn_id
        assert state.current.advance.generation == token.generation
        assert state.current.audio_id is None
        assert state.completed_rounds == index + 1
        assert handler(state).generated(token, '{"next_question":"changed"}') is state
        with pytest.raises(ValueError):
            play(state)
        state = handler(state).synthesized(state.operation, uuid4())
    assert state.operation is None
    assert state.phase == "READY_TO_FINISH"
    assert handler(state).allowed_actions == {"finish", "restart"}
    with pytest.raises(ValueError):
        handler(state).generated(saved.operation, NEXT)
    with pytest.raises(ValueError):
        record(state)
    manifest = handler(state).request_finish(state.attempt_id)
    assert manifest.prompt == prompt
    assert len(set(ids)) == target
    assert [(t.turn_id, t.answer.recording_id) for t in manifest.turns] == ids
    assert all(t.initial and t.answer.audio == AUDIO for t in manifest.turns)
    assert [t.answer.recognition.transcript for t in manifest.turns] == list(
        map(str, range(target))
    )
    assert handler(state).request_finish(state.attempt_id) == manifest
    assert handler(state, status="SEALED").allowed_actions == {"restart"}


@pytest.mark.parametrize("target", [False, 0, -1, 1.5, None])
def test_invalid_target(target):
    with pytest.raises(ValueError):
        start(target)


def test_delivery_and_replay_receipts():
    state = start(1)
    playing = play(state)
    error = fail(playing)
    for blocked in (state, playing, error):
        with pytest.raises(ValueError):
            record(blocked)
        with pytest.raises(ValueError):
            play(blocked, True)
    recovered = retry(error)
    assert recovered.operation.media_id != playing.operation.media_id
    with pytest.raises(ValueError):
        handler(recovered).delivered(playing.operation)
    waiting = deliver(recovered)
    assert waiting.replay_count == 0
    replay = play(waiting, True)
    assert handler(replay).allowed_actions == {"restart"}
    with pytest.raises(ValueError):
        record(replay)
    failed = fail(replay)
    assert failed.current.initial == waiting.current.initial
    assert failed.replay_count == 0
    assert failed == waiting
    assert handler(failed).allowed_actions == {"restart", "replay", "record"}
    assert record(failed).phase == Step.RECORD
    with pytest.raises(ValueError):
        handler(failed).retry(replay.operation)
    recovery = play(failed, True)
    assert recovery.operation.media_id != replay.operation.media_id
    with pytest.raises(ValueError):
        handler(recovery).delivered(replay.operation)
    once = deliver(recovery)
    assert handler(once).delivered(recovery.operation) is once
    assert once.replay_count == 1
    twice = deliver(play(once, True))
    assert twice.replay_count == 2
    assert twice.current.audio_id == state.prompt.audio_id
    assert twice.completed_rounds == 0
    finished = recognize(save(stop(record(twice))))
    assert (
        handler(finished).request_finish(state.attempt_id).current.replays == twice.current.replays
    )


def test_save_asr_and_silence_are_distinct():
    saving = stop(record(deliver(play(start()))))
    for blocked in (saving, fail(saving)):
        assert not blocked.current.answer
        with pytest.raises(ValueError):
            handler(blocked).generated(blocked.operation, NEXT)
        with pytest.raises(ValueError):
            handler(blocked).recognized(
                blocked.operation, uuid4(), Recognition(uuid4(), "TRANSCRIBED", "x")
            )
    resumed = retry(fail(saving))
    with pytest.raises(ValueError):
        handler(resumed).saved(saving.operation, saving.operation.media_id, AUDIO)
    rid = saving.operation.media_id
    for audio in (
        replace(AUDIO, byte_length=0),
        replace(AUDIO, has_audio=False),
        replace(AUDIO, duration_seconds=0),
        replace(AUDIO, sha256=""),
    ):
        with pytest.raises(ValueError):
            handler(resumed).saved(resumed.operation, rid, audio)
    saved = save(resumed)
    assert handler(saved).saved(resumed.operation, rid, AUDIO) is saved
    with pytest.raises(ValueError):
        handler(saved).saved(resumed.operation, rid, replace(AUDIO, sha256="b" * 64))
    with pytest.raises(ValueError):
        handler(saved).saved(resumed.operation, uuid4(), AUDIO)
    with pytest.raises(ValueError):
        handler(saved).generated(saved.operation, NEXT)
    with pytest.raises(ValueError):
        record(saved)
    error = fail(saved)
    assert error.completed_rounds == 0
    assert error.current.answer.audio == AUDIO
    assert error.current.answer.recognition is None
    pending = retry(error)
    silence = Recognition(uuid4(), "NO_RECOGNIZED_SPEECH", "", "verified_empty")
    with pytest.raises(ValueError):
        handler(pending).recognized(saved.operation, rid, silence)
    with pytest.raises(ValueError):
        handler(pending).recognized(pending.operation, uuid4(), silence)
    done = recognize(pending, silence)
    assert done.completed_rounds == 1
    assert done.current.answer.recognition == silence
    assert handler(done).followup_input(done.operation, system_prompt="now")["history"] == [
        {"question": QUESTION, "asr_text": "", "no_recognized_speech": True}
    ]


@pytest.mark.parametrize(
    ("semantic", "text"),
    [
        ("LOW_CONFIDENCE", None),
        ("PROVIDER_ERROR", None),
        ("TRANSCRIBED", " "),
        ("NO_RECOGNIZED_SPEECH", "injected"),
    ],
)
def test_unconfirmed_recognition(semantic, text):
    with pytest.raises(ValueError):
        Recognition(uuid4(), semantic, text, "reason")


@pytest.mark.parametrize("bad", ["{", "[]", "{}", '{"next_question":" "}', '{"next_question":42}'])
def test_bounded_generation_and_recovery_of_frozen_question(bad):
    saved = save(stop(record(deliver(play(start())))))
    state = recognize(saved, retries=1)
    first = state.operation
    automatic = handler(state).generated(first, bad)
    assert automatic.operation.retries_left == 0
    assert automatic.operation.generation != first.generation
    assert automatic.operation.turn_id == first.turn_id
    assert automatic.operation.step == first.step == Step.ADVANCE
    assert handler(automatic).allowed_actions == {"restart"}
    with pytest.raises(ValueError):
        handler(automatic).generated(first, NEXT)
    error = handler(automatic).generated(automatic.operation, bad)
    assert error.operation.error == "INVALID_QUESTION"
    assert error.phase == "RECOVERABLE_ERROR"
    assert handler(error, 10).allowed_actions == {"retry", "restart"}
    with pytest.raises(ValueError):
        handler(error).generated(error.operation, NEXT)
    again = retry(error, 1)
    assert again.operation.retries_left == 1
    ready = retry(fail(fail(again)))
    tts = handler(ready).generated(ready.operation, '{"next_question":"new?"}')
    assert len(tts.turns) == 2
    assert tts.turns[0] == state.current
    assert tts.current.question == "new?"
    resumed = retry(fail(tts))
    with pytest.raises(ValueError):
        handler(resumed).synthesized(tts.operation, uuid4())
    with pytest.raises(ValueError):
        handler(resumed).generated(first, NEXT)
    audio = uuid4()
    second = handler(resumed).synthesized(resumed.operation, audio)
    waiting = deliver(retry(fail(play(second))))
    assert waiting.current.turn_id == tts.current.turn_id
    assert waiting.current.audio_id == audio
    assert waiting.current.question == "new?"
    with pytest.raises(ValueError):
        handler(waiting).record(state.current.turn_id)
    with pytest.raises(ValueError):
        replace(
            waiting,
            operation=replace(
                record(waiting).operation, media_id=saved.current.answer.recording_id
            ),
        )
    assert recognize(save(stop(record(waiting)))).phase == "READY_TO_FINISH"


def test_restart_is_independent_and_old_operations_are_isolated():
    playing = play(start())
    recording = record(deliver(playing))
    saving = stop(recording)
    saved = save(saving)
    advance = recognize(saved)
    tts = handler(advance).generated(advance.operation, NEXT)
    for state in (playing, recording, saving, saved, advance, tts, fail(tts)):
        with pytest.raises(ValueError):
            handler(state).request_restart(uuid4())
        prompt = handler(state).request_restart(state.attempt_id)
        fresh = Dialogue.start(uuid4(), prompt)
        assert fresh.current.turn_id != state.current.turn_id
        assert fresh.current.question == QUESTION
        assert not fresh.current.answer and not fresh.current.initial
        assert fresh.completed_rounds == fresh.replay_count == 0
        for blocked in (
            handler(state, current=fresh.attempt_id),
            handler(state, session="INPUT_CLOSED"),
            handler(state, status="ABANDONED"),
        ):
            assert not blocked.allowed_actions
            with pytest.raises(ValueError):
                blocked.request_restart(state.attempt_id)
        with pytest.raises(ValueError):
            handler(fresh).request_restart(state.attempt_id)
    with pytest.raises(ValueError):
        handler(play(fresh)).delivered(playing.operation)
    with pytest.raises(ValueError):
        handler(fresh).generated(advance.operation, NEXT)
    with pytest.raises(ValueError):
        handler(tts, current=fresh.attempt_id).synthesized(tts.operation, uuid4())
    assert saved.current.answer.audio == AUDIO


def test_restore_rejects_broken_chain_and_missing_operations():
    asr = save(stop(record(deliver(play(start())))))
    with pytest.raises(ValueError):
        replace(asr, operation=None)
    advance = recognize(asr)
    tts = handler(advance).generated(advance.operation, NEXT)
    second = handler(tts).synthesized(tts.operation, uuid4())
    finished = recognize(save(stop(record(deliver(play(second))))))
    first, last = finished.turns
    assert finished.current_round == finished.prompt.target_rounds
    for turns in (
        (first, first),
        (first, replace(last, advance=None)),
        (first, replace(last, advance=replace(last.advance, previous_turn_id=uuid4()))),
        (replace(first, initial=None), last),
        (replace(first, question="changed"), last),
        (first, replace(last, answer=first.answer)),
        (first, replace(last, initial=first.initial)),
        (last, first),
    ):
        with pytest.raises(ValueError):
            replace(finished, turns=turns)
    assert handler(finished).allowed_actions == {"finish", "restart"}
    for blocked in (
        handler(finished, status="SEALED"),
        handler(finished, session="INPUT_CLOSED"),
        handler(finished, current=uuid4()),
    ):
        assert "finish" not in blocked.allowed_actions
        with pytest.raises(ValueError):
            blocked.request_finish(finished.attempt_id)
    assert (
        handler(finished, status="SEALED").request_restart(finished.attempt_id) == finished.prompt
    )


def test_failed_replays_are_released_and_late_results_cannot_count():
    waiting = deliver(play(start()))
    first = play(waiting, True)
    second = play(fail(first), True)
    pending = play(fail(second), True)
    done = deliver(pending)
    for old in (first.operation, second.operation):
        for state in (pending, done):
            with pytest.raises(ValueError):
                handler(state).delivered(old)
            with pytest.raises(ValueError):
                handler(state).failed(old, "TIMEOUT")
    for state in (pending, done):
        assert (
            handler(state).play(state.current.turn_id, pending.operation.media_id, replay=True)
            is state
        )
        for stale in (first.operation.media_id, second.operation.media_id, state.current.initial):
            with pytest.raises(ValueError):
                handler(state).play(state.current.turn_id, stale, replay=True)
    assert done.current.replays == (pending.operation.media_id,)
    assert handler(done).delivered(pending.operation) is done
    with pytest.raises(ValueError):
        replace(done, operation=pending.operation)
    with pytest.raises(ValueError):
        handler(done).delivered(replace(pending.operation, step=Step.PLAY))


def test_dynamic_playback_uses_the_same_audio_after_recovery():
    advance = recognize(save(stop(record(deliver(play(start()))))))
    tts = handler(advance).generated(advance.operation, NEXT)
    dynamic_audio = uuid4()
    ready = handler(tts).synthesized(tts.operation, dynamic_audio)
    waiting = deliver(play(ready))
    pending = play(waiting, True)
    assert pending.current.audio_id == dynamic_audio
    assert pending.current.audio_id != ready.prompt.audio_id
    with pytest.raises(ValueError):
        play(pending, True)
    pending = play(fail(pending), True)
    assert pending.current.audio_id == dynamic_audio
    with pytest.raises(ValueError):
        handler(pending).delivered(replace(pending.operation, attempt_id=uuid4()))
    completed = deliver(pending)
    assert completed.current.audio_id == dynamic_audio
    assert completed.replay_count == 1
    assert completed.current_round == 2
    assert completed.completed_rounds == 1


def test_all_silent_rounds_remain_eligible_without_fabricated_transcripts():
    state = start(2)
    for index in range(2):
        evidence = Recognition(uuid4(), "NO_RECOGNIZED_SPEECH", None, "verified_empty")
        state = recognize(save(stop(record(deliver(play(state))))), evidence)
        if index == 0:
            state = handler(state).generated(state.operation, NEXT)
            state = handler(state).synthesized(state.operation, uuid4())
    manifest = handler(state).request_finish(state.attempt_id)
    assert manifest.completed_rounds == 2
    assert all(t.answer.recognition.transcript is None for t in manifest.turns)
    assert len({t.answer.recognition.evidence_id for t in manifest.turns}) == 2


@pytest.mark.parametrize("historical", [False, True])
def test_restore_requires_initial_before_any_replay(historical):
    state = deliver(play(deliver(play(start())), replay=True))
    if historical:
        advance = recognize(save(stop(record(state))))
        state = handler(advance).generated(advance.operation, NEXT)
    broken = replace(state.turns[0], initial=None)
    with pytest.raises(ValueError):
        replace(state, turns=(broken, *state.turns[1:]))


@pytest.mark.parametrize(
    "change",
    [
        {"attempt_id": uuid4()},
        {"turn_id": uuid4()},
        {"step": Step.PLAY},
        {"error": "TIMEOUT"},
        {"error": " "},
        {"retries_left": 1},
    ],
)
def test_restore_checks_pending_replay_owner_and_phase(change):
    state = play(deliver(play(start())), replay=True)
    with pytest.raises(ValueError):
        replace(state, operation=replace(state.operation, **change))


@pytest.mark.parametrize("stage", ["recording", "uploading", "failed"])
def test_explicit_lost_recording_release_preserves_dynamic_turn_and_history(stage):
    advance = recognize(save(stop(record(deliver(play(start()))))))
    tts = handler(advance).generated(advance.operation, NEXT)
    ready = handler(tts).synthesized(tts.operation, uuid4())
    waiting = deliver(play(deliver(play(ready)), True))
    recording = record(waiting)
    saving = stop(recording)
    lost = replace({"recording": recording, "uploading": saving, "failed": fail(saving)}[stage])
    assert lost.operation.media_id == recording.operation.media_id
    assert "release_lost_recording" in handler(lost).allowed_actions
    for blocked in (
        handler(lost, session="INPUT_CLOSED"),
        handler(lost, current=uuid4()),
        handler(lost, status="ABANDONED"),
    ):
        with pytest.raises(ValueError):
            blocked.release_lost_recording(lost.operation)
    released = handler(lost).release_lost_recording(lost.operation)
    assert released == waiting
    fresh = record(released)
    assert fresh.operation.media_id != lost.operation.media_id
    uploading = stop(fresh)
    accepted = save(uploading)
    finished = recognize(accepted)
    for state in (released, fresh, uploading, accepted, fail(accepted), finished):
        with pytest.raises(ValueError):
            handler(state).release_lost_recording(lost.operation)
        with pytest.raises(ValueError):
            handler(state).saved(saving.operation, saving.operation.media_id, AUDIO)
    assert "release_lost_recording" not in handler(accepted).allowed_actions
    assert finished.current.answer.recording_id == fresh.operation.media_id
    assert finished.turns[0] == waiting.turns[0]
    assert finished.replay_count == 1
    assert handler(finished).request_finish(finished.attempt_id) == finished
    prompt = handler(lost).request_restart(lost.attempt_id)
    restarted = stop(record(deliver(play(Dialogue.start(uuid4(), prompt)))))
    with pytest.raises(ValueError):
        handler(restarted).saved(saving.operation, saving.operation.media_id, AUDIO)


def test_refresh_and_repeated_recovery_preserve_budget_and_checkpoint():
    state = start()
    playing = play(state)
    playing = retry(fail(playing), retries=1)
    automatic = fail(playing)
    assert automatic.operation.retries_left == 0
    assert automatic.current == state.current
    with pytest.raises(ValueError):
        handler(automatic).delivered(playing.operation)
    saving = stop(record(deliver(automatic)), retries=1)
    for checkpoint in (saving, save(saving, retries=1)):
        exhausted = fail(checkpoint)
        assert exhausted.operation.retries_left == 0
        stopped = handler(replace(exhausted), retries=5).failed(exhausted.operation, "ERROR")
        for _ in range(3):
            assert stopped.phase == "RECOVERABLE_ERROR"
            assert stopped.turns == checkpoint.turns
            resumed = retry(stopped)
            assert resumed.operation.turn_id == checkpoint.current.turn_id
            assert resumed.operation.step == checkpoint.operation.step
            assert resumed.operation.generation > stopped.operation.generation
            with pytest.raises(ValueError):
                handler(resumed).failed(checkpoint.operation, "LATE")
            stopped = fail(resumed)
        assert handler(stopped).request_restart(stopped.attempt_id) == state.prompt
        if checkpoint is saving:
            assert save(retry(stopped)).current.answer.recording_id == saving.operation.media_id
        else:
            assert recognize(retry(stopped)).completed_rounds == 1
