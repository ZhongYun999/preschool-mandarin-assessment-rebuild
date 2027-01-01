"""Continuously advance formal Speaking and Dialogue interactions."""

import argparse
import json
import logging
import os
import signal
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from time import monotonic
from traceback import extract_tb

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.database import create_database_engine
from app.evaluation import provider_config
from app.evaluation.dashscope_asr import DashScopeASR, process_requirement
from app.media.audio_inspection import AudioError, AudioTools
from app.media.dashscope_tts import DashScopeSynthesizer, TTSError
from app.media.fixed_audio import Synthesizer
from app.media.recording_store import RecordingStore
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE
from app.task_types import dialogue_worker, speaking_asr_worker, speaking_guidance_worker
from app.task_types.dialogue_models import DialogueOperation
from app.task_types.dialogue_providers import QwenRecognition
from app.task_types.dialogue_providers import build_worker as build_dialogue_worker
from app.task_types.interaction_query import current_interaction
from app.task_types.speaking_asr import SpeakingASR
from app.task_types.speaking_guidance import GuidanceAudio, SpeakingHelpRequest
from app.task_types.speaking_tts_worker import run_audio

LOG = logging.getLogger(__name__)
BATCH_SIZE = 16
IDLE_SECONDS = 1.0
DATABASE_BACKOFF_SECONDS = 5.0


class ConfigurationError(ValueError):
    pass


def _prompt(path):
    value = path.read_text(encoding="utf-8")
    if not value.strip():
        raise ValueError("Empty system prompt")
    return value


def _candidates(engine, identity, attempt_id, *conditions):
    query = (
        current_interaction(select(identity), attempt_id, TEACHER_MANAGEMENT_SCOPE)
        .where(*conditions)
        .order_by(identity)
        .limit(BATCH_SIZE)
    )
    after = None
    while True:
        page = query if after is None else query.where(identity > after)
        with Session(engine) as db:
            ids = db.scalars(page).all()
        # No scanning transaction survives the yield into an external call.
        yield from ids
        if len(ids) < BATCH_SIZE:
            return
        after = ids[-1]


def _report(kind, identity, started, status, error=None):
    LOG.info(
        "%s id=%s status=%s error=%s elapsed=%.2fs",
        kind,
        identity,
        status,
        error or "-",
        monotonic() - started,
    )


@dataclass
class InteractionWorker:
    dialogue: dialogue_worker.DialogueWorker
    asr: DashScopeASR
    asr_requirement: dict
    guidance: speaking_guidance_worker.QwenGuidance
    guidance_prompt: Path
    guidance_contract: dict
    tts: Synthesizer

    def _dialogue(self):
        engine = self.dialogue.engine
        work = dialogue_worker.claim(engine, scope=TEACHER_MANAGEMENT_SCOPE)
        if work is None:
            return False
        started = monotonic()
        accepted = self.dialogue.execute(work)
        with Session(engine) as db:
            error = db.scalar(
                select(DialogueOperation.error).where(
                    DialogueOperation.attempt_id == work.operation.attempt_id
                )
            )
        _report(
            f"Dialogue {work.operation.step.value}",
            work.operation.attempt_id,
            started,
            "stale" if not accepted else ("blocked" if error else "advanced"),
            error,
        )
        return True

    def _speaking_asr(self):
        engine = self.dialogue.engine
        for operation_id in _candidates(
            engine,
            SpeakingASR.operation_id,
            SpeakingASR.attempt_id,
            SpeakingASR.status == "WAITING",
        ):
            started = monotonic()
            work = speaking_asr_worker.claim(
                engine, operation_id, self.asr_requirement, scope=TEACHER_MANAGEMENT_SCOPE
            )
            if work is None:
                continue
            accepted = speaking_asr_worker.execute(engine, work, self.asr)
            with Session(engine) as db:
                status, error = db.execute(
                    select(SpeakingASR.status, SpeakingASR.error_code).where(
                        SpeakingASR.operation_id == operation_id
                    )
                ).one()
            _report("Speaking ASR", operation_id, started, status if accepted else "stale", error)
            return True
        return False

    def _speaking_guidance(self):
        engine = self.dialogue.engine
        job = SpeakingHelpRequest
        for help_id in _candidates(
            engine, job.help_request_id, job.attempt_id, job.status == "WAITING"
        ):
            started = monotonic()
            try:
                prompt = _prompt(self.guidance_prompt)
            except (OSError, ValueError):
                if speaking_guidance_worker.fail_configuration(
                    engine, help_id, scope=TEACHER_MANAGEMENT_SCOPE
                ):
                    _report(
                        "Speaking guidance",
                        help_id,
                        started,
                        "FAILED",
                        "GUIDANCE_CONFIGURATION_UNAVAILABLE",
                    )
                    return True
                continue
            work = speaking_guidance_worker.claim(
                engine,
                help_id,
                prompt=prompt,
                contract=self.guidance_contract,
                scope=TEACHER_MANAGEMENT_SCOPE,
            )
            if work is None:
                continue
            accepted = speaking_guidance_worker.execute(engine, work, self.guidance)
            with Session(engine) as db:
                status, error = db.execute(
                    select(job.status, job.error_code).where(job.help_request_id == help_id)
                ).one()
            _report("Speaking guidance", help_id, started, status if accepted else "stale", error)
            return True
        return False

    def _speaking_tts(self):
        engine = self.dialogue.engine
        audio = GuidanceAudio
        ready_help = (
            select(SpeakingHelpRequest.help_request_id)
            .where(
                SpeakingHelpRequest.help_request_id == audio.help_request_id,
                SpeakingHelpRequest.attempt_id == audio.attempt_id,
                SpeakingHelpRequest.status == "READY",
            )
            .exists()
        )
        for audio_id in _candidates(
            engine,
            audio.audio_id,
            audio.attempt_id,
            audio.status.in_(("WAITING", "SENDING", "SAVED")),
            ready_help,
        ):
            started = monotonic()
            result = run_audio(
                engine,
                audio_id,
                self.dialogue.audio,
                self.tts,
                self.dialogue.tts_config,
                scope=TEACHER_MANAGEMENT_SCOPE,
            )
            if result in {"ready", "unknown", "failed"}:
                with Session(engine) as db:
                    error = db.scalar(select(audio.error_code).where(audio.audio_id == audio_id))
                _report("Speaking TTS", audio_id, started, result, error)
                return True
        return False

    def run_once(self, stop: Event | None = None) -> int:
        """Recover expired leases, then attempt at most one operation of each kind."""
        if stop is not None and stop.is_set():
            return 0
        with Session(self.dialogue.engine) as db, db.begin():
            count = speaking_asr_worker.recover_expired(db, scope=TEACHER_MANAGEMENT_SCOPE)
            count += speaking_guidance_worker.recover_expired(db, scope=TEACHER_MANAGEMENT_SCOPE)
        for consume in (
            self._dialogue,
            self._speaking_asr,
            self._speaking_guidance,
            self._speaking_tts,
        ):
            if stop is not None and stop.is_set():
                break
            count += consume()
        return count

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                if not self.run_once(stop):
                    stop.wait(IDLE_SECONDS)
            except OperationalError as exc:
                LOG.warning("Interaction database unavailable error=%s", type(exc.orig).__name__)
                stop.wait(DATABASE_BACKOFF_SECONDS)


def build_worker(engine) -> InteractionWorker:
    required = (
        "DASHSCOPE_API_KEY",
        "DASHSCOPE_REGION",
        "DASHSCOPE_WORKSPACE",
        "DIALOGUE_PROMPT_FILE",
        "SPEAKING_GUIDANCE_PROMPT_FILE",
        "SPEAKING_GUIDANCE_MODEL",
        "INTERACTION_TTS_CONFIG_JSON",
    )
    env = {name: os.environ.get(name, "").strip() for name in required}
    missing = [name for name, value in env.items() if not value]
    if missing:
        raise ConfigurationError("Missing configuration: " + ", ".join(missing))

    guidance_prompt = Path(env["SPEAKING_GUIDANCE_PROMPT_FILE"])
    try:
        _prompt(guidance_prompt)
    except (OSError, ValueError):
        raise ConfigurationError("Speaking system prompt is unreadable or empty") from None

    recordings = RecordingStore()
    root = os.environ.get("INTERACTION_DERIVED_AUDIO_ROOT")
    derived = RecordingStore(Path(root) if root else recordings.root / "interaction-derived")
    tools = AudioTools()
    region, workspace = env["DASHSCOPE_REGION"], env["DASHSCOPE_WORKSPACE"]
    try:
        requirement = process_requirement(tools, region, workspace)
    except (AudioError, OSError, ValueError):
        raise ConfigurationError(
            "Invalid DashScope ASR settings or unavailable FFmpeg/FFprobe"
        ) from None

    asr = DashScopeASR(recordings, derived, tools)
    try:
        dialogue = build_dialogue_worker(
            engine,
            region=region,
            workspace=workspace,
            tts_config=json.loads(env["INTERACTION_TTS_CONFIG_JSON"]),
            recordings=recordings,
            recognition=QwenRecognition(asr, requirement),
        )
    except (ValueError, OSError, TTSError):
        raise ConfigurationError(
            "Invalid interaction TTS settings or unavailable Dialogue prompt"
        ) from None
    try:
        with Session(engine) as db, db.begin():
            provider_config.resolve(db)
    except provider_config.CredentialUnavailable:
        raise ConfigurationError(
            "Dialogue active LLM configuration or credential is unavailable"
        ) from None

    return InteractionWorker(
        dialogue,
        asr,
        requirement,
        speaking_guidance_worker.QwenGuidance(),
        guidance_prompt,
        {
            "provider": "dashscope",
            "model": env["SPEAKING_GUIDANCE_MODEL"],
            "region": region,
            "workspace": workspace,
        },
        DashScopeSynthesizer(),
    )


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    for name in (LOG.name, speaking_asr_worker.__name__, speaking_guidance_worker.__name__):
        logging.getLogger(name).setLevel(logging.INFO)
    stop = Event()

    def stop_worker(_signum, _frame):
        stop.set()

    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop_worker)
    engine = None
    try:
        try:
            engine = create_database_engine()
        except (ValueError, RuntimeError):
            raise ConfigurationError(
                "DATABASE_URL must configure PostgreSQL with psycopg"
            ) from None
        worker = build_worker(engine)
        LOG.info(
            "Interaction worker started scope=%s configuration=ready", TEACHER_MANAGEMENT_SCOPE
        )
        worker.run(stop)
        return 0
    except ConfigurationError as exc:
        LOG.error("Interaction startup failed: %s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001 - report errors without logging raw parameters
        frame = extract_tb(exc.__traceback__)[-1]
        LOG.error(
            "Interaction worker stopped error=%s at %s:%s",
            type(exc).__name__,
            frame.name,
            frame.lineno,
        )
        return 1
    finally:
        if engine is not None:
            engine.dispose()
        LOG.info("Interaction worker stopped")


if __name__ == "__main__":
    raise SystemExit(main())
