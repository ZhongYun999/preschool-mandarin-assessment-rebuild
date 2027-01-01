"""Measure every frozen Dialogue answer in one generic evaluation job."""

from app.evaluation import dialogue_acoustic_contract as contract
from app.evaluation.dialogue_source import dialogue_source
from app.evaluation.identity import InputIdentityConflict
from app.evaluation.qa_acoustic import measure_recording
from app.evaluation.worker import AdapterResult, InputSnapshot, KnownFailure
from app.media.pcm_energy import energy_metrics


class DialogueAcoustic:
    def __init__(self, original_store, derived_store, tools):
        self.original_store = original_store
        self.derived_store = derived_store
        self.tools = tools

    def resolve_inputs(self, session, submission, revision, requirement):
        if (
            (requirement.get("source"), requirement.get("version"))
            != (contract.SOURCE, contract.VERSION)
            or not contract.valid_parameters(requirement.get("parameters"))
            or "depends_on" in requirement
        ):
            raise InputIdentityConflict("Frozen Dialogue acoustic evaluation contract is invalid")
        turns, identities = dialogue_source(session, submission, revision)
        return InputSnapshot(
            refs={
                "contract": dict(contract.CONTRACT),
                "parameters": requirement["parameters"],
                "attempt_id": str(submission.attempt_id),
                "turns": identities,
            },
            payload={
                "recordings": [
                    {
                        key: turn[key]
                        for key in ("recording_id", "storage_ref", "sha256", "media_type")
                    }
                    for turn in turns
                ],
            },
        )

    def evaluate(self, inputs, requirement):
        params = requirement["parameters"]
        turns = []
        for identity, recording in zip(
            inputs.refs["turns"], inputs.payload["recordings"], strict=True
        ):
            stats, evidence = measure_recording(
                recording, params, self.original_store, self.derived_store, self.tools
            )
            if (
                evidence["recording_id"] != identity["recording_id"]
                or evidence["original_sha256"] != identity["sha256"]
            ):
                raise KnownFailure("INPUT_IDENTITY_CONFLICT")
            turns.append(
                {
                    "turn_id": identity["turn_id"],
                    "position": identity["position"],
                    "stats": stats,
                    "metrics": energy_metrics(stats),
                    "audio_evidence": evidence,
                }
            )
        payload = {"contract": dict(contract.CONTRACT), "turns": turns}
        return AdapterResult(
            payload=payload,
            provider="local",
            model=contract.ALGORITHM,
            engine_version=contract.ALGORITHM,
        )

    def validate_result(self, result, requirement):
        return (result.provider, result.model, result.engine_version) == (
            "local",
            contract.ALGORITHM,
            contract.ALGORITHM,
        ) and contract.valid_payload(result.payload, requirement["parameters"])
