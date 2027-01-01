"""Caller-authorized, transaction-scoped Dialogue commands. Never dispatch providers here."""

from dataclasses import asdict, dataclass
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.media.audio_inspection import AudioInfo
from app.media.fixed_audio import AudioStore, FixedAudio, text_hash
from app.media.recording import Recording
from app.media.recording_store import RecordingStore
from app.sessions.assessment_session import _identity
from app.sessions.submission import Playback, _locked, _open, _revision
from app.task_types.dialogue import (
    Access,
    Advancement,
    Answer,
    Dialogue,
    DialogueHandler,
    Execution,
    FrozenPrompt,
    Recognition,
    Step,
    Turn,
)
from app.task_types.dialogue_models import DialogueAudio, DialogueOperation, DialogueTurn


@dataclass(frozen=True)
class Resource:
    storage_ref: str
    sha256: str
    media_type: str


def confirmed_recognition(evidence_id, payload):
    """Use the same per-response confirmation on receipt and when sealing."""
    if not isinstance(payload, dict):
        raise TypeError("Missing recognition payload")
    text = payload.get("text")
    if payload.get("status") == "TEXT":
        return Recognition(evidence_id, "TRANSCRIBED", text)
    elif (
        payload.get("status") == "NO_TEXT"
        and "text" in payload
        and isinstance(payload.get("reason"), str)
        and payload.get("confirmed_no_speech") is True
    ):
        return Recognition(evidence_id, "NO_RECOGNIZED_SPEECH", text, payload.get("reason"))
    else:
        raise ValueError("Unconfirmed ASR response")


def recording_recognition(evidence_id, evidence, recording_id, sha256):
    """Resolve confirmed recognition from its persisted recording evidence."""
    payload = evidence["result"]["payload"]
    if evidence["recording_id"] != str(recording_id) or evidence["sha256"] != sha256:
        raise ValueError("Mismatched ASR recording")
    if "audio_evidence" in payload:
        media = payload["audio_evidence"]
        if media["recording_id"] != evidence["recording_id"] or media["original_sha256"] != sha256:
            raise ValueError("Mismatched ASR source")
    return confirmed_recognition(evidence_id, payload)


def _restore_turn(row, audio, prompt, plays, saved, op):
    first = row.position == 1
    if first and audio:
        raise ValueError("Unexpected dynamic audio")
    audio_id = prompt.audio_id if first else audio.audio_id if audio else None
    guide = initial = original = None
    generation = 0
    replays = []
    for sequence, p in enumerate(plays, 1):
        if p.status == "STARTED" and sequence != len(plays):
            raise ValueError("Unresolved earlier playback")
        needs_guide = first and prompt.guide_audio_id is not None and guide is None
        target = prompt.guide_audio_id if needs_guide else audio_id
        expected = (target, None) if first else (None, target)
        if (
            p.dialogue_sequence != sequence
            or not target
            or (p.audio_id, p.dialogue_audio_id) != expected
        ):
            raise ValueError("Wrong playback sequence or audio")
        if initial:
            if p.kind != "USER_REPLAY":
                raise ValueError("Duplicate initial playback")
            if p.status == "COMPLETED":
                replays.append(p.playback_id)
            continue
        if original is None:
            if p.kind != ("GUIDE" if needs_guide else "INITIAL_PROMPT"):
                raise ValueError("Missing required playback")
            original = p.playback_id
        elif p.kind != "TECHNICAL_RETRY" or p.retry_of_id != original:
            raise ValueError("Broken initial playback chain")
        if p.status == "COMPLETED":
            if needs_guide:
                guide = p.playback_id
                original = None
                generation = 0
            else:
                initial = p.playback_id
        else:
            generation += 1
    if (
        generation
        and not initial
        and (
            not op
            or op.turn_id != row.turn_id
            or op.generation != generation - 1
            or op.media_id != plays[-1].playback_id
        )
    ):
        raise ValueError("Missing initial playback progress")
    recognition = None
    if row.evidence_id:
        recognition = Recognition(row.evidence_id, row.semantic, row.transcript, row.reason)
        if not saved:
            raise ValueError("Recognition without recording")
    answer = None
    if saved:
        try:
            info = AudioInfo(**saved.dialogue_inspection, sha256=saved.sha256)
        except TypeError as exc:
            raise ValueError("Invalid recording inspection") from exc
        answer = Answer(saved.recording_id, info, recognition)
    return guide, Turn(
        row.turn_id,
        prompt.prompt_text if first else row.question,
        audio_id,
        None if first else Advancement(row.previous_id, row.generation),
        initial,
        tuple(replays),
        answer,
    )


class DialogueStore:
    """Each command reloads under the public lock order, even in a reused Session."""

    def __init__(
        self,
        db: Session,
        *,
        session_id: UUID,
        session_task_id: UUID,
        attempt_id: UUID,
        automatic_retries: int,
    ):
        self.db = db
        self.session_id = session_id
        self.task_id = session_task_id
        self.attempt_id = attempt_id
        self.automatic_retries = automatic_retries

    def _prompt(self) -> FrozenPrompt:
        task, attempt = _locked(self.db, self.session_id, self.task_id, self.attempt_id)
        _open(task, attempt)
        return self._frozen(task)

    def _frozen(self, task):
        revision = _revision(self.db, task)
        if revision.task_type != "dialogue":
            raise ValueError("Not a dialogue")
        fixed = {
            row.role: row
            for row in self.db.scalars(
                select(FixedAudio)
                .where(FixedAudio.paper_entry_id == task.paper_entry_id)
                .execution_options(populate_existing=True)
            )
        }
        expected = {"prompt": revision.prompt_text}
        if revision.guide_text:
            expected["guide"] = revision.guide_text
        for role, source in expected.items():
            resource = fixed.get(role)
            if (
                not resource
                or resource.status != "READY"
                or resource.task_revision_id != revision.task_revision_id
                or resource.source_text != source
                or resource.text_sha256 != text_hash(source)
            ):
                raise ValueError("Missing or inconsistent frozen audio")
        return FrozenPrompt(
            task.paper_entry_id,
            revision.task_revision_id,
            revision.prompt_text,
            fixed["prompt"].audio_id,
            revision.target_rounds,
            revision.ai_followup_scope,
            fixed["guide"].audio_id if revision.guide_text else None,
        )

    def _rows(self, model):
        return (
            select(model)
            .where(model.attempt_id == self.attempt_id)
            .execution_options(populate_existing=True)
        )

    def initialize(self) -> Dialogue:
        prompt = self._prompt()
        if self.db.scalar(self._rows(DialogueTurn)):
            return self._restore(prompt).state
        if any(
            self.db.scalar(self._rows(model)) for model in (Recording, Playback, DialogueOperation)
        ):
            raise ValueError("Cannot initialize over existing dialogue facts")
        state = Dialogue.start(self.attempt_id, prompt)
        self.db.add(
            DialogueTurn(attempt_id=self.attempt_id, turn_id=state.current.turn_id, position=1)
        )
        self.db.flush()
        return state

    def load(self) -> DialogueHandler:
        return self._restore(self._prompt())

    def read(self, task, attempt, session_status) -> DialogueHandler:
        """Project the caller's repeatable-read snapshot without locking or initializing."""
        if (
            task.session_id != self.session_id
            or task.session_task_id != self.task_id
            or attempt.session_task_id != self.task_id
            or attempt.attempt_id != self.attempt_id
            or task.current_attempt_id != self.attempt_id
        ):
            raise ValueError("Wrong dialogue identity")
        return self._restore(
            self._frozen(task), Access(session_status, task.current_attempt_id, attempt.status)
        )

    def operation(self) -> Execution | None:
        """Read only the execution token for upload preflight. Never authorizes a write."""
        pending = self.db.get(DialogueOperation, self.attempt_id, populate_existing=True)
        op = None
        if pending:
            op = Execution(
                self.attempt_id,
                pending.turn_id,
                Step(pending.step),
                pending.media_id,
                pending.generation,
                pending.retries_left,
                pending.error,
            )
        return op

    def _restore(self, prompt: FrozenPrompt, access: Access | None = None) -> DialogueHandler:
        rows = self.db.execute(
            self._rows(DialogueTurn)
            .add_columns(DialogueAudio)
            .outerjoin(DialogueAudio, DialogueAudio.turn_id == DialogueTurn.turn_id)
            .order_by(DialogueTurn.position)
        ).all()
        op = self.operation()
        plays = {}
        active = []
        for p in self.db.scalars(self._rows(Playback).order_by(Playback.dialogue_sequence)):
            if not p.dialogue_turn_id:
                raise ValueError("Unbound dialogue playback")
            plays.setdefault(p.dialogue_turn_id, []).append(p)
            if p.status == "STARTED":
                active.append(
                    (
                        p.dialogue_turn_id,
                        p.playback_id,
                        Step.REPLAY
                        if p.kind == "USER_REPLAY"
                        else Step.GUIDE
                        if p.audio_id and p.audio_id == prompt.guide_audio_id
                        else Step.PLAY,
                    )
                )
        answers = {}
        for r in self.db.scalars(self._rows(Recording)):
            if not r.dialogue_turn_id:
                raise ValueError("Unbound dialogue recording")
            if r.status == "SAVED":
                answers[r.dialogue_turn_id] = r
            if r.status == "STARTED":
                active.append(
                    (
                        r.dialogue_turn_id,
                        r.recording_id,
                        Step.SAVE if op and op.step == Step.SAVE else Step.RECORD,
                    )
                )
        expected = []
        if op and op.media_id:
            if op.step in (Step.GUIDE, Step.PLAY) and op.stopped:
                history = plays.get(op.turn_id)
                if (
                    not history
                    or history[-1].playback_id != op.media_id
                    or history[-1].status != "FAILED"
                ):
                    raise ValueError("Missing stopped playback")
            else:
                expected.append((op.turn_id, op.media_id, op.step))
        if active != expected:
            raise ValueError("Inconsistent media operation")
        turns = []
        guide = None
        for position, (row, audio) in enumerate(rows, 1):
            if row.position != position:
                raise ValueError("Missing dialogue turn")
            receipt, turn = _restore_turn(
                row, audio, prompt, plays.get(row.turn_id, ()), answers.get(row.turn_id), op
            )
            if position == 1:
                guide = receipt
            turns.append(turn)
        state = Dialogue(self.attempt_id, prompt, tuple(turns), op, guide)
        return DialogueHandler(
            state,
            access or Access("IN_PROGRESS", self.attempt_id, "OPEN"),
            automatic_retries=self.automatic_retries,
        )

    def _persist(self, state: Dialogue) -> Dialogue:
        current = self.db.get(DialogueOperation, self.attempt_id)
        if current and current.claim_token is not None:
            raise ValueError("Dialogue operation belongs to an active worker")
        if state.operation:
            self.db.merge(DialogueOperation(**asdict(state.operation)))
        elif current:
            self.db.delete(current)
        self.db.flush()
        return state

    def requested_media(self, model, request_id, turn_id):
        _identity(request_id)
        existing = self.db.scalar(self._rows(model).where(model.request_id == request_id))
        if existing and existing.dialogue_turn_id != turn_id:
            raise ValueError("Request belongs to a different turn")
        return existing

    def question_audio(self, state: Dialogue, store: AudioStore):
        turn = state.current
        if turn.advance:
            audio = self.db.get(DialogueAudio, turn.audio_id)
            if not audio or audio.turn_id != turn.turn_id:
                raise ValueError("Missing question audio")
            return store.read(audio.storage_ref, audio.sha256), audio.media_type
        fixed = self.db.get(FixedAudio, state.delivery_audio_id)
        return store.read(fixed.storage_ref, fixed.content_sha256), fixed.media_type

    def _playback(self, state, request_id, previous=None):
        turn = state.current
        op = state.operation
        last = self.db.scalar(
            self._rows(Playback)
            .where(Playback.dialogue_turn_id == turn.turn_id)
            .order_by(Playback.dialogue_sequence.desc())
            .limit(1)
        )
        kind = {Step.REPLAY: "USER_REPLAY", Step.GUIDE: "GUIDE", Step.PLAY: "INITIAL_PROMPT"}[
            op.step
        ]
        self.db.add(
            Playback(
                playback_id=op.media_id,
                attempt_id=self.attempt_id,
                dialogue_turn_id=turn.turn_id,
                dialogue_sequence=last.dialogue_sequence + 1 if last else 1,
                request_id=request_id,
                status="STARTED",
                kind="TECHNICAL_RETRY" if previous else kind,
                retry_of_id=(previous.retry_of_id or previous.playback_id) if previous else None,
                audio_id=None if turn.advance else state.delivery_audio_id,
                dialogue_audio_id=turn.audio_id if turn.advance else None,
            )
        )
        return self._persist(state)

    def play(
        self,
        turn_id: UUID,
        request_id: str,
        *,
        replay: bool,
        store: AudioStore,
        guide: bool = False,
    ):
        handler = self.load()
        existing = self.requested_media(Playback, request_id, turn_id)
        if existing:
            if existing.kind != (
                "GUIDE" if guide else "USER_REPLAY" if replay else "INITIAL_PROMPT"
            ):
                raise ValueError("Playback request conflicts")
            return handler.state
        state = handler.play(turn_id, replay=replay, guide=guide)
        self.question_audio(state, store)
        return self._playback(state, request_id)

    def delivered(self, token: Execution, store: AudioStore):
        handler = self.load()
        state = handler.delivered(token)
        if state is handler.state:
            return state
        self.question_audio(handler.state, store)
        self.db.get(Playback, token.media_id).status = "COMPLETED"
        return self._persist(state)

    def record(self, turn_id: UUID, request_id: str):
        handler = self.load()
        if self.requested_media(Recording, request_id, turn_id):
            return handler.state
        state = handler.record(turn_id)
        self.db.add(
            Recording(
                recording_id=state.operation.media_id,
                attempt_id=self.attempt_id,
                dialogue_turn_id=turn_id,
                request_id=request_id,
                status="STARTED",
            )
        )
        return self._persist(state)

    def stop(self, token: Execution):
        return self._persist(self.load().stop(token))

    def release_lost_recording(self, token: Execution):
        state = self.load().release_lost_recording(token)
        self.db.get(Recording, token.media_id).status = "CANCELLED"
        return self._persist(state)

    def upload(
        self,
        recording_id,
        expected_operation,
        info: AudioInfo,
        resource: Resource,
        store: RecordingStore,
    ):
        """End recording and accept inspected bytes in one locked transition."""
        handler = self.load()
        row = self.db.get(Recording, recording_id)
        if not row or row.attempt_id != self.attempt_id or not row.dialogue_turn_id:
            raise ValueError("Unknown recording")
        if row.status == "SAVED":
            if (row.storage_ref, row.sha256, row.media_type) != (
                resource.storage_ref,
                resource.sha256,
                resource.media_type,
            ):
                raise ValueError("Recording upload conflicts")
            return row
        op = handler.pending_result
        if (
            row.status != "STARTED"
            or not op
            or op != expected_operation
            or op.media_id != recording_id
        ):
            raise ValueError("Stale upload")
        if op.step == Step.RECORD:
            handler = DialogueHandler(
                handler.stop(op), handler.access, automatic_retries=self.automatic_retries
            )
        self._save(handler, handler.state.operation, info, resource, store)
        return row

    def saved(self, token: Execution, info: AudioInfo, resource: Resource, store: RecordingStore):
        """The caller inspects immutable staged bytes before acquiring transaction locks."""
        return self._save(self.load(), token, info, resource, store)

    def _save(self, handler, token, info, resource, store):
        state = handler.saved(token, token.media_id, info)
        row = self.db.get(Recording, token.media_id)
        if resource.sha256 != info.sha256 or not resource.media_type:
            raise ValueError("Wrong recording metadata")
        if state is handler.state:
            if (row.storage_ref, row.media_type) != (resource.storage_ref, resource.media_type):
                raise ValueError("Conflicting recording resource")
            return state
        store.verify(resource.storage_ref, resource.sha256)
        if store.path(resource.storage_ref, resource.sha256).stat().st_size != info.byte_length:
            raise ValueError("Wrong recording length")
        row.storage_ref = resource.storage_ref
        row.sha256 = resource.sha256
        row.media_type = resource.media_type
        row.status = "SAVED"
        inspection = asdict(info)
        del inspection["sha256"]
        row.dialogue_inspection = inspection
        return self._persist(state)

    def recognized(
        self,
        token: Execution,
        recording_id: UUID,
        result: Recognition,
        *,
        evidence: dict | None = None,
    ):
        state = self.load().recognized(token, recording_id, result)
        row = self.db.get(DialogueTurn, token.turn_id)
        row.evidence_id = result.evidence_id
        row.asr_evidence = evidence
        row.semantic = result.semantic
        row.transcript = result.transcript
        row.reason = result.reason
        return self._persist(state)

    def generated(self, token: Execution, response: str):
        handler = self.load()
        state = handler.generated(token, response)
        if state is handler.state:
            return state
        if state.current_round > handler.state.current_round:
            turn = state.current
            self.db.add(
                DialogueTurn(
                    turn_id=turn.turn_id,
                    attempt_id=self.attempt_id,
                    position=state.current_round,
                    previous_id=turn.advance.previous_turn_id,
                    generation=turn.advance.generation,
                    question=turn.question,
                )
            )
            self.db.flush()
        return self._persist(state)

    def synthesized(self, token: Execution, resource: Resource, store: AudioStore):
        state = self.load().synthesized(token, uuid4())
        store.read(resource.storage_ref, resource.sha256)
        self.db.add(
            DialogueAudio(
                audio_id=state.current.audio_id, turn_id=token.turn_id, **asdict(resource)
            )
        )
        return self._persist(state)

    def failed(self, token: Execution, code: str, *, store: AudioStore | None = None):
        handler = self.load()
        state = handler.failed(token, code)
        if token.step in (Step.GUIDE, Step.PLAY, Step.REPLAY):
            old = self.db.get(Playback, token.media_id)
            if state.operation and not state.operation.stopped:
                if store is None:
                    raise ValueError("Playback recovery needs audio store")
                try:
                    self.question_audio(state, store)
                except (ValueError, OSError):
                    # The failure is real even when the resource cannot be dispatched again.
                    state = handler.failed(token, code, retry_available=False)
                else:
                    old.status = "FAILED"
                    return self._playback(state, str(uuid4()), old)
            old.status = "FAILED"
        return self._persist(state)

    def retry(
        self,
        token: Execution,
        *,
        store: AudioStore | None = None,
        request_id: str | None = None,
        accept_unknown: bool = False,
    ):
        state = self.load().retry(token, accept_unknown=accept_unknown)
        if token.step in (Step.GUIDE, Step.PLAY):
            if store is None:
                raise ValueError("Playback recovery needs audio store")
            self.question_audio(state, store)
            return self._playback(
                state, request_id or str(uuid4()), self.db.get(Playback, token.media_id)
            )
        return self._persist(state)
