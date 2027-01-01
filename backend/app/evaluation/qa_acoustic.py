"""Measure the single frozen QA recording through the generic evaluation worker."""

import tempfile
import wave
from dataclasses import asdict
from pathlib import Path

from app.evaluation import qa_acoustic_contract as contract
from app.evaluation.source_identity import recording_input
from app.evaluation.worker import AdapterResult, InputSnapshot, KnownFailure
from app.media.audio_inspection import AudioError, verified_copy
from app.media.audio_normalization import AudioSpec, prepare_audio
from app.media.pcm_energy import energy_metrics, measure_internal_energy


def measure(stream, params):
    return energy_metrics(measure_internal_energy(stream, params))


def measure_recording(recording, params, original_store, derived_store, tools):
    try:
        prepared = prepare_audio(
            recording,
            AudioSpec(**params["audio_spec"]),
            original_store,
            derived_store,
            tools,
        )
        store = original_store if prepared.reused_original else derived_store
        with tempfile.TemporaryDirectory(prefix="acoustic-") as tmp:
            path = Path(tmp) / "verified.wav"
            verified_copy(
                store,
                prepared.storage_ref,
                prepared.output.sha256,
                path,
                tools.max_decoded_bytes,
            )
            with path.open("rb") as stream:
                stats = measure_internal_energy(stream, params)
    except AudioError as exc:
        raise KnownFailure(exc.code) from None
    except (wave.Error, EOFError):
        raise KnownFailure("ACOUSTIC_AUDIO_INVALID") from None
    except OSError:
        raise KnownFailure("ACOUSTIC_AUDIO_UNAVAILABLE") from None
    return stats, {
        "recording_id": prepared.recording_id,
        "original_sha256": prepared.original_sha256,
        "normalized_sha256": prepared.output.sha256,
        "processing_id": prepared.processing_id,
        "reused_original": prepared.reused_original,
        "audio_spec": asdict(prepared.spec),
    }


class QaAcoustic:
    def __init__(self, original_store, derived_store, tools):
        self.original_store = original_store
        self.derived_store = derived_store
        self.tools = tools

    def resolve_inputs(self, session, submission, revision, requirement):
        recording = recording_input(session, submission)
        return InputSnapshot(
            refs={key: recording[key] for key in ("recording_id", "sha256", "media_type")},
            payload={"recording": recording},
        )

    def evaluate(self, inputs, requirement):
        params = requirement["parameters"]
        if not contract.valid_parameters(params):
            raise KnownFailure("ACOUSTIC_CONTRACT_UNAVAILABLE")
        recording = inputs.payload["recording"]
        stats, evidence = measure_recording(
            recording, params, self.original_store, self.derived_store, self.tools
        )

        return AdapterResult(
            payload={
                "contract": dict(contract.CONTRACT),
                "metrics": energy_metrics(stats),
                "audio_evidence": evidence,
            },
            provider="local",
            model=contract.ALGORITHM,
            engine_version=contract.ALGORITHM,
        )

    def validate_result(self, result, requirement):
        return (
            (result.provider, result.model, result.engine_version)
            == ("local", contract.ALGORITHM, contract.ALGORITHM)
            and contract.valid_payload(result.payload)
            and result.payload["audio_evidence"]["audio_spec"]
            == requirement["parameters"]["audio_spec"]
        )
