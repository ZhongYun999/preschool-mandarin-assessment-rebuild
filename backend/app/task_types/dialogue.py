"""Dialogue facts and single-event transitions for one Attempt.

Bind a fresh handler to locked, authorized session facts for each command. Persist
the returned snapshot (including the execution token) atomically before dispatch.
The caller owns request deduplication, locks, resource verification and sealing.
"""

import json
import math
import re
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import pairwise
from uuid import UUID, uuid4

from app.media.audio_inspection import AudioInfo


def _invalid_constant(value: str):
    raise ValueError("Non-JSON numeric constant")


@dataclass(frozen=True)
class FrozenPrompt:
    paper_entry_id: UUID
    task_revision_id: UUID
    prompt_text: str
    audio_id: UUID
    target_rounds: int
    ai_followup_scope: str | None

    def __post_init__(self):
        if type(self.target_rounds) is not int or self.target_rounds <= 0:
            raise ValueError("Dialogue requires a positive target")
        if not self.prompt_text.strip() or not self.audio_id:
            raise ValueError("Missing published prompt")


class Step(StrEnum):
    PLAY = "PLAYING_QUESTION"
    REPLAY = "REPLAYING_QUESTION"
    RECORD = "RECORDING_ANSWER"
    SAVE = "SAVING_ANSWER"
    ASR = "PROCESSING_ASR"
    ADVANCE = "GENERATING_QUESTION"
    TTS = "PREPARING_AUDIO"


@dataclass(frozen=True)
class Execution:
    attempt_id: UUID
    turn_id: UUID
    step: Step
    operation_id: UUID
    execution_id: UUID
    retries_left: int
    error: str | None = None

    def __post_init__(self):
        if type(self.retries_left) is not int or self.retries_left < 0:
            raise ValueError("Invalid remaining retry count")

    @property
    def stopped(self):
        return self.error is not None


@dataclass(frozen=True)
class Recognition:
    """Verified provider mapping and reference to original evidence."""

    evidence_id: UUID
    semantic: str
    transcript: str | None
    reason: str | None = None

    def __post_init__(self):
        if not self.evidence_id:
            raise ValueError("Missing ASR evidence")
        if (
            self.semantic == "TRANSCRIBED"
            and isinstance(self.transcript, str)
            and self.transcript.strip()
        ):
            return
        if (
            self.semantic == "NO_RECOGNIZED_SPEECH"
            and self.transcript in (None, "")
            and self.reason
            and self.reason.strip()
        ):
            return
        raise ValueError("Unconfirmed ASR result")


@dataclass(frozen=True)
class Answer:
    recording_id: UUID
    audio: AudioInfo
    recognition: Recognition | None = None

    def __post_init__(self):
        audio = self.audio
        if (
            not audio.has_audio
            or audio.byte_length <= 0
            or not math.isfinite(audio.duration_seconds)
            or audio.duration_seconds <= 0
            or not re.fullmatch("[0-9a-f]{64}", audio.sha256)
        ):
            raise ValueError("Invalid inspected recording")


@dataclass(frozen=True)
class Delivery:
    """Logical playback and the successful receipt, possibly a technical retry."""

    playback_id: UUID
    execution_id: UUID


@dataclass(frozen=True)
class Turn:
    turn_id: UUID
    question: str
    audio_id: UUID | None
    advance: Execution | None = None
    initial: Delivery | None = None
    replays: tuple[Delivery, ...] = ()
    answer: Answer | None = None
    failed_replays: tuple[Execution, ...] = ()

    @property
    def retryable_replays(self):
        completed = {delivery.playback_id for delivery in self.replays}
        return {f.operation_id: f for f in self.failed_replays if f.operation_id not in completed}

    @property
    def source(self):
        return "PRESET" if self.advance is None else "LLM"

    @property
    def complete(self):
        return bool(self.audio_id and self.initial and self.answer and self.answer.recognition)


@dataclass(frozen=True)
class Dialogue:
    attempt_id: UUID
    prompt: FrozenPrompt
    turns: tuple[Turn, ...]
    operation: Execution | None = None

    def __post_init__(self):
        if not self.turns or len(self.turns) > self.prompt.target_rounds:
            raise ValueError("Invalid dialogue length")
        first = self.turns[0]
        if (
            first.advance is not None
            or first.question != self.prompt.prompt_text
            or first.audio_id != self.prompt.audio_id
        ):
            raise ValueError("Wrong published question")
        if len({t.turn_id for t in self.turns}) != len(self.turns):
            raise ValueError("Duplicate turn")
        recordings = [t.answer.recording_id for t in self.turns if t.answer]
        if len(set(recordings)) != len(recordings):
            raise ValueError("Recording reused across turns")
        delivered = [d.playback_id for t in self.turns for d in (t.initial, *t.replays) if d]
        if len(set(delivered)) != len(delivered):
            raise ValueError("Duplicate playback receipt")
        for turn in self.turns:
            if turn.initial is None and (turn.replays or turn.failed_replays):
                raise ValueError("Replay without initial delivery")
            for failed in turn.failed_replays:
                if (
                    failed.attempt_id != self.attempt_id
                    or failed.turn_id != turn.turn_id
                    or failed.step != Step.REPLAY
                    or not isinstance(failed.error, str)
                    or not failed.error.strip()
                ):
                    raise ValueError("Invalid failed replay")
        for previous, following in pairwise(self.turns):
            edge = following.advance
            if (
                not previous.complete
                or not edge
                or edge.step != Step.ADVANCE
                or edge.stopped
                or edge.attempt_id != self.attempt_id
                or edge.turn_id != previous.turn_id
                or not following.question.strip()
            ):
                raise ValueError("Broken dialogue history")

        turn = self.current
        op = self.operation
        if op and (op.attempt_id != self.attempt_id or op.turn_id != turn.turn_id):
            raise ValueError("Operation outside current turn")
        if not turn.audio_id:
            valid = not turn.initial and not turn.answer and op and op.step == Step.TTS
        elif not turn.initial:
            valid = not turn.answer and (not op or op.step == Step.PLAY)
        elif not turn.answer:
            valid = not op or op.step in (Step.REPLAY, Step.RECORD, Step.SAVE)
        elif not turn.answer.recognition:
            valid = op and op.step == Step.ASR
        elif len(self.turns) < self.prompt.target_rounds:
            valid = op and op.step == Step.ADVANCE
        else:
            valid = op is None
        if not valid:
            raise ValueError("Operation inconsistent with confirmed facts")

    @classmethod
    def start(cls, attempt_id: UUID, prompt: FrozenPrompt):
        return cls(attempt_id, prompt, (Turn(uuid4(), prompt.prompt_text, prompt.audio_id),))

    @property
    def current(self):
        return self.turns[-1]

    @property
    def current_round(self):
        return len(self.turns)

    @property
    def completed_rounds(self):
        return sum(turn.complete for turn in self.turns)

    @property
    def replay_count(self):
        return sum(len(turn.replays) for turn in self.turns)

    @property
    def phase(self):
        if self.operation:
            return "RECOVERABLE_ERROR" if self.operation.stopped else self.operation.step.value
        if not self.current.initial:
            return "QUESTION_READY"
        if not self.current.answer:
            return "WAITING_ANSWER"
        return "READY_TO_FINISH"


@dataclass(frozen=True)
class Access:
    session_status: str
    current_attempt_id: UUID | None
    attempt_status: str


class DialogueHandler:
    def __init__(self, state: Dialogue, access: Access, *, automatic_retries: int):
        if type(automatic_retries) is not int or automatic_retries < 0:
            raise ValueError("Invalid retry budget")
        self.state = state
        self.access = access
        self.automatic_retries = automatic_retries

    @property
    def _current(self):
        return (
            self.access.session_status == "IN_PROGRESS"
            and self.access.current_attempt_id == self.state.attempt_id
        )

    @property
    def allowed_actions(self) -> frozenset[str]:
        if not self._current:
            return frozenset()
        if self.access.attempt_status == "SEALED":
            return frozenset({"restart"})
        if self.access.attempt_status != "OPEN":
            return frozenset()
        normal = {
            "QUESTION_READY": {"play"},
            "WAITING_ANSWER": {"replay", "record"},
            Step.RECORD: {"stop"},
            "RECOVERABLE_ERROR": {"retry"},
            "READY_TO_FINISH": {"finish"},
        }
        turn = self.state.current
        if turn.retryable_replays:
            normal["WAITING_ANSWER"].add("retry_replay")
        return frozenset({"restart", *normal.get(self.state.phase, ())})

    def _require(self, action: str, expected_attempt_id: UUID):
        if expected_attempt_id != self.state.attempt_id or action not in self.allowed_actions:
            raise ValueError("Stale or unavailable dialogue action")

    def _pending(self, token: Execution, step: Step):
        if (
            not self._current
            or self.access.attempt_status != "OPEN"
            or token != self.state.operation
            or token.step != step
            or token.stopped
        ):
            raise ValueError("Stale or unexpected dialogue result")

    def _update(self, turn: Turn, step: Step | None = None, identity: UUID | None = None):
        operation = None
        if step:
            operation = Execution(
                self.state.attempt_id,
                turn.turn_id,
                step,
                identity or uuid4(),
                uuid4(),
                self.automatic_retries,
            )
        turns = (
            self.state.turns
            if turn.turn_id != self.state.current.turn_id
            else self.state.turns[:-1]
        )
        return replace(self.state, turns=(*turns, turn), operation=operation)

    def play(self, turn_id: UUID, playback_id: UUID, *, replay: bool):
        turn = self.state.current
        if turn_id != turn.turn_id or not playback_id:
            raise ValueError("Invalid playback identity")
        step = Step.REPLAY if replay else Step.PLAY
        pending = self.state.operation
        if pending and pending.step == step and pending.operation_id == playback_id:
            return self.state
        for previous in self.state.turns:
            initial = previous.initial and previous.initial.playback_id == playback_id
            repeated = any(d.playback_id == playback_id for d in previous.replays) or any(
                f.operation_id == playback_id for f in previous.failed_replays
            )
            if initial or repeated:
                if previous.turn_id != turn_id or replay != repeated:
                    raise ValueError("Playback identity already bound")
                return self.state
        self._require("replay" if replay else "play", self.state.attempt_id)
        return self._update(turn, step, playback_id)

    def retry_replay(self, failed: Execution):
        self._require("retry_replay", failed.attempt_id)
        turn = self.state.current
        if failed != turn.retryable_replays.get(failed.operation_id):
            raise ValueError("Stale replay retry")
        return self._update(turn, Step.REPLAY, failed.operation_id)

    def delivered(self, token: Execution):
        """Consume only a verified complete receipt. Interruptions go through failed()."""
        if token.step not in (Step.PLAY, Step.REPLAY):
            raise ValueError("Expected playback")
        turn = self.state.current
        receipt = Delivery(token.operation_id, token.execution_id)
        if receipt == turn.initial or receipt in turn.replays:
            return self.state
        self._pending(token, token.step)
        if token.step == Step.REPLAY:
            return self._update(replace(turn, replays=(*turn.replays, receipt)))
        return self._update(replace(turn, initial=receipt))

    def record(self, turn_id: UUID, recording_id: UUID):
        self._require("record", self.state.attempt_id)
        if (
            turn_id != self.state.current.turn_id
            or not recording_id
            or any(t.answer and t.answer.recording_id == recording_id for t in self.state.turns)
        ):
            raise ValueError("Invalid recording identity")
        return self._update(self.state.current, Step.RECORD, recording_id)

    def stop(self, token: Execution):
        self._require("stop", token.attempt_id)
        self._pending(token, Step.RECORD)
        return self._update(self.state.current, Step.SAVE, token.operation_id)

    def saved(self, token: Execution, recording_id: UUID, audio: AudioInfo):
        """AudioInfo comes from inspect_audio on the persisted recording."""
        if (
            token.step != Step.SAVE
            or token.attempt_id != self.state.attempt_id
            or recording_id != token.operation_id
        ):
            raise ValueError("Wrong answer identity")
        for turn in self.state.turns:
            if turn.turn_id == token.turn_id and turn.answer:
                if (recording_id, audio) != (turn.answer.recording_id, turn.answer.audio):
                    raise ValueError("Conflicting saved answer")
                return self.state
        self._pending(token, Step.SAVE)
        return self._update(
            replace(self.state.current, answer=Answer(recording_id, audio)), Step.ASR
        )

    def recognized(self, token: Execution, recording_id: UUID, result: Recognition):
        self._pending(token, Step.ASR)
        turn = self.state.current
        if turn.answer.recording_id != recording_id or not isinstance(result, Recognition):
            raise ValueError("Invalid recognition for this answer")
        answer = replace(turn.answer, recognition=result)
        step = Step.ADVANCE if self.state.current_round < self.state.prompt.target_rounds else None
        return self._update(replace(turn, answer=answer), step)

    def followup_input(self, token: Execution, *, system_prompt: str):
        self._pending(token, Step.ADVANCE)
        history = []
        for turn in self.state.turns:
            asr = turn.answer.recognition
            history.append(
                {
                    "question": turn.question,
                    "asr_text": asr.transcript,
                    "no_recognized_speech": asr.semantic == "NO_RECOGNIZED_SPEECH",
                }
            )
        return {
            "system_prompt": system_prompt,
            "ai_followup_scope": self.state.prompt.ai_followup_scope,
            "history": history,
        }

    def generated(self, token: Execution, response: str):
        # The incoming edge on the next turn is also the previous turn's T fact.
        if any(t.advance == token for t in self.state.turns):
            return self.state
        self._pending(token, Step.ADVANCE)
        try:
            data = json.loads(response, parse_constant=_invalid_constant)
            question = data.get("next_question") if isinstance(data, dict) else None
            if not isinstance(question, str) or not question.strip() or "\x00" in question:
                raise ValueError("Missing or unusable question")
            question.encode("utf-8")
        except (ValueError, TypeError, RecursionError):
            return self.failed(token, "INVALID_QUESTION")
        return self._update(Turn(uuid4(), question, None, advance=token), Step.TTS)

    def synthesized(self, token: Execution, audio_id: UUID):
        self._pending(token, Step.TTS)
        if not audio_id:
            raise ValueError("Missing question audio")
        return self._update(replace(self.state.current, audio_id=audio_id))

    def failed(self, token: Execution, code: str):
        self._pending(token, token.step)
        if not code.strip() or token.step == Step.RECORD:
            raise ValueError("Expected technical failure")
        if token.step == Step.REPLAY:
            failed = replace(token, error=code, retries_left=0)
            turn = self.state.current
            return self._update(replace(turn, failed_replays=(*turn.failed_replays, failed)))
        if token.retries_left:
            return replace(
                self.state,
                operation=replace(token, execution_id=uuid4(), retries_left=token.retries_left - 1),
            )
        return replace(self.state, operation=replace(token, error=code))

    def retry(self, token: Execution):
        self._require("retry", token.attempt_id)
        if token != self.state.operation:
            raise ValueError("Stale retry")
        return self._update(self.state.current, token.step, token.operation_id)

    def request_finish(self, expected_attempt_id: UUID):
        """Ordered immutable manifest for the caller's explicit submission transaction."""
        self._require("finish", expected_attempt_id)
        return self.state

    def request_restart(self, expected_attempt_id: UUID):
        """Only qualify replacement. Session allocates the new Attempt and calls start."""
        self._require("restart", expected_attempt_id)
        return self.state.prompt
