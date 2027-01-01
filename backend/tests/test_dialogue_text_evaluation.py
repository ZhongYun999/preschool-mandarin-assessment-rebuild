"""Formal Dialogue text contract, frozen facts, and offline backend integration."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_dialogue_http import GUIDE, QUESTION, Api
from test_dialogue_providers import configure, runtime
from test_dialogue_store import Flow
from test_dialogue_submission import finish
from test_dialogue_worker import drain, upload, worker

from app.api.assessment_repetition import get_recording_store
from app.api.teacher_api import get_audio_store
from app.evaluation import dialogue_text_contract as contract
from app.evaluation.dialogue_source import dialogue_source
from app.evaluation.identity import InputIdentityConflict
from app.evaluation.models import EvaluationJob, RawEvaluation
from app.main import app
from app.scoring.registry import DIALOGUE_TEXT_CONTRACT, PRODUCTION_REGISTRY, Registry
from app.sessions.assessment_session import TEACHER_MANAGEMENT_SCOPE
from app.sessions.submission import EvaluationIntent, Submission
from app.task_types.dialogue_models import DialogueTurn
from app.taskbank.models import TaskRevision
from app.workers.background import build_evaluation_worker

pytest_plugins = ("test_dialogue_providers",)
REQUIREMENT = {
    "source": contract.SOURCE,
    "version": contract.VERSION,
    "parameters": {
        "prompt_version": contract.PROMPT_VERSION,
        "prompt_sha256": contract.PROMPT_SHA256,
    },
}
RESULT = {
    "participation_interaction_score": 1.5,
    "vocabulary_grammar_score": 0.75,
    "relevance_pragmatics_score": 1,
    "dimension_reasons": {
        "participation_interaction": "能回应问题",
        "vocabulary_grammar": "表达清楚",
        "relevance_pragmatics": "符合情境",
    },
    "review_recommended": True,
    "review_reasons": ["转写有歧义"],
}


@pytest.mark.parametrize(
    ("key", "value"),
    [(key, value) for key, bands in contract.BANDS.items() for value in sorted(bands)],
)
def test_all_text_bands(key, value):
    result = contract.parse_result(json.dumps({**RESULT, key: float(value)}))
    assert result[key] == float(value)
    assert contract.valid_result(result)


@pytest.mark.parametrize(
    "payload",
    [
        {**RESULT, "vocabulary_grammar_score": True},
        {**RESULT, "vocabulary_grammar_score": "0.75"},
        {**RESULT, "vocabulary_grammar_score": float("nan")},
        {**RESULT, "vocabulary_grammar_score": float("inf")},
        {**RESULT, "vocabulary_grammar_score": -1},
        {**RESULT, "participation_interaction_score": 0.75},
        {**RESULT, "score": 4},
        {**RESULT, "review_recommended": 1},
        {**RESULT, "review_reasons": [" "]},
        {**RESULT, "dimension_reasons": {}},
        {"status": "INSUFFICIENT_EVIDENCE", "reasons": []},
    ],
)
def test_rejects_invalid_result(payload):
    with pytest.raises(ValueError) as exc:
        contract.parse_result(json.dumps(payload))
    assert not isinstance(exc.value, contract.InsufficientEvidence)


def test_exact_decimals_duplicate_keys_and_insufficient_evidence():
    text = json.dumps(RESULT)
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        contract.parse_result(
            text.replace(
                '"review_recommended": true',
                '"review_recommended": false, "review_recommended": true',
            )
        )
    with pytest.raises(ValueError, match="Invalid Dialogue text score"):
        contract.parse_result(text.replace("0.75", "0.7500000000000000001"))
    with pytest.raises(contract.InsufficientEvidence):
        contract.parse_result('{"status":"INSUFFICIENT_EVIDENCE","reasons":["上下文不足"]}')
    assert PRODUCTION_REGISTRY.supports("dialogue", REQUIREMENT)
    assert not PRODUCTION_REGISTRY.supports("qa", REQUIREMENT)
    assert not PRODUCTION_REGISTRY.supports("speaking", REQUIREMENT)
    assert not PRODUCTION_REGISTRY.supports("dialogue", {**REQUIREMENT, "parameters": {}})


@pytest.fixture
def dialogue(db, bank, client, tmp_path, monkeypatch, request):
    # Only the test plugin declares the production evaluation contract.
    from test_publication import TestPlugin

    plugin = TestPlugin()
    plugin.evaluation_requirements["dialogue"] = [REQUIREMENT]
    registry = Registry([plugin], [DIALOGUE_TEXT_CONTRACT])
    monkeypatch.setattr("test_dialogue_store.registry", lambda: registry)
    monkeypatch.setattr("test_dialogue_http.registry", lambda: registry)
    target = getattr(request, "param", 2)
    flow = Flow(db, bank, tmp_path, target, guide=GUIDE)
    app.dependency_overrides[get_audio_store] = lambda: flow.audio
    app.dependency_overrides[get_recording_store] = lambda: flow.upload[-1]
    return Api(db, client, flow, scope=TEACHER_MANAGEMENT_SCOPE)


def sealed(a, evaluator, *, replay=False):
    for index in range(a.flow.target):
        if replay and index == 0:
            a.finish(a.play("guide", "GUIDE"))
            a.finish(a.play("initial"))
            a.finish(a.play("replay", "USER_REPLAY"))
            recording = a.record()
            assert a.upload(recording).status_code == 200
        else:
            upload(a)
        drain(evaluator)
    reply = finish(a)
    assert reply.status_code == 200, reply.text
    return UUID(reply.json()["submission_id"])


def _revision(session, submission):
    return session.get(TaskRevision, UUID(submission.inputs["task_revision_id"]))


def _provider_response(provider, content):
    choice = {"finish_reason": "stop", "message": {"role": "assistant", "content": content}}
    if provider == "dashscope":
        return httpx.Response(
            200,
            json={
                "output": {"choices": [choice]},
                "model": "qwen-plus",
                "request_id": "rating-1",
            },
        )
    return httpx.Response(
        200,
        json={
            "choices": [choice],
            "model": "deepseek-flash",
            "id": "rating-1",
        },
    )


@pytest.mark.parametrize(
    ("dialogue", "provider"), [(1, "dashscope"), (3, "deepseek")], indirect=["dialogue"]
)
def test_full_dialogue_runs_one_formal_request_and_saves_only_result(
    dialogue, provider, network, monkeypatch
):
    # The process worker runs through the real adapters with synthetic transport.
    configure(dialogue, "dashscope")
    sid = sealed(dialogue, runtime(dialogue, monkeypatch), replay=True)
    configure(dialogue, provider)
    process_calls = len(network.requests)
    tts = dict(network.tts)
    result = {**RESULT, "review_recommended": provider == "dashscope"}
    network.responses["chat"] = _provider_response(provider, json.dumps(result))
    with Session(dialogue.db) as session:
        assert session.scalars(select(EvaluationJob)).all() == []
        assert len(session.scalars(select(EvaluationIntent)).all()) == 1

    backend = build_evaluation_worker(dialogue.db)
    assert backend.run_once()
    assert not backend.run_once()
    assert network.tts == tts
    assert len(network.requests) == process_calls + 1
    step, call = network.requests[-1]
    assert step == "chat"
    messages = call.get("input", call)["messages"]
    assert messages[0] == {"role": "system", "content": contract.PROMPT}
    body = json.loads(messages[1]["content"])
    assert body["task"]["target_rounds"] == dialogue.flow.target
    assert body["task"]["prompt_text"] == QUESTION and GUIDE not in messages[1]["content"]
    assert "ai_followup_scope" not in messages[1]["content"]
    assert body["turns"] == [
        {
            "position": i,
            "question": QUESTION if i == 1 else "一样的问题？",
            "semantic": "TRANSCRIBED",
            "transcript": "小猫",
        }
        for i in range(1, dialogue.flow.target + 1)
    ]

    with Session(dialogue.db) as session:
        job = session.scalars(select(EvaluationJob)).one()
        raw = session.scalars(select(RawEvaluation)).one()
        submission = session.get(Submission, sid)
        assert job.requirement == REQUIREMENT
        assert job.status == raw.status == "READY"
        assert raw.submission_id == sid
        assert raw.input_fingerprint == job.input_fingerprint
        assert raw.input_refs == job.input_refs and raw.execution_snapshot == job.execution_snapshot
        assert raw.execution_snapshot["execution_contract"] == f"{provider}-dialogue-text/1"
        assert (
            raw.payload["evaluation"] == result
            and raw.payload["prompt_sha256"] == contract.PROMPT_SHA256
        )
        assert raw.provider == provider
        assert (
            PRODUCTION_REGISTRY.review_recommendation(job.requirement, raw.payload)
            == result["review_recommended"]
        )
        assert [row["asr_evidence_id"] for row in raw.input_refs["dependencies"]["turns"]] == [
            turn["asr"]["evidence_id"] for turn in submission.inputs["turns"]
        ]
        stored = json.dumps(
            [raw.payload, raw.input_refs, raw.execution_snapshot], ensure_ascii=False
        )
        assert all(
            key not in stored
            for key in ("小猫", GUIDE, "fake-llm-key", "fake-asr-key", "replay_count")
        )
        assert not {"score", "speech_clarity_fluency_score"} & raw.payload["evaluation"].keys()


@pytest.mark.parametrize(
    ("outcome", "status", "code"),
    [
        ("empty", "FAILED", "LLM_INSUFFICIENT_EVIDENCE"),
        ("insufficient", "FAILED", "LLM_INSUFFICIENT_EVIDENCE"),
        ("invalid", "INVALID", "INVALID_RESULT"),
        ("authentication", "FAILED", "LLM_AUTHENTICATION"),
        ("unknown", "UNKNOWN", "EXTERNAL_OUTCOME_UNKNOWN"),
    ],
)
@pytest.mark.parametrize("dialogue", [1], indirect=True)
def test_failure_has_no_dimensions(dialogue, network, tmp_path, outcome, status, code):
    configure(dialogue, "deepseek")
    evaluator = worker(dialogue, tmp_path)
    if outcome == "empty":
        evaluator.asr.payload = {
            "status": "NO_TEXT",
            "text": "",
            "confirmed_no_speech": True,
            "reason": "confirmed",
        }
    sid = sealed(dialogue, evaluator)
    if outcome == "insufficient":
        reply = _provider_response(
            "deepseek", '{"status":"INSUFFICIENT_EVIDENCE","reasons":["不足"]}'
        )
    elif outcome in ("authentication", "unknown"):
        reply = httpx.Response(401 if outcome == "authentication" else 503)
    else:
        reply = _provider_response("deepseek", "{}")
    network.responses["chat"] = reply
    backend = build_evaluation_worker(dialogue.db)
    assert backend.run_once()
    assert not backend.run_once()
    assert len(network.requests) == (0 if outcome == "empty" else 1)
    with Session(dialogue.db) as session:
        job = session.scalars(select(EvaluationJob)).one()
        raw = session.scalars(select(RawEvaluation)).one()
        assert raw.submission_id == sid and raw.payload is None
        assert (job.status, job.error_code) == (raw.status, raw.error_code) == (status, code)


def test_confirmed_no_text_stays_a_separate_turn_semantic(dialogue, network, tmp_path):
    configure(dialogue, "deepseek")
    w = worker(dialogue, tmp_path)
    w.asr.payload = {
        "status": "NO_TEXT",
        "text": "",
        "confirmed_no_speech": True,
        "reason": "silence",
    }
    upload(dialogue)
    drain(w)
    w.asr.payload = {"status": "TEXT", "text": "之后的回应"}
    upload(dialogue)
    drain(w)
    assert finish(dialogue).status_code == 200
    network.responses["chat"] = _provider_response("deepseek", json.dumps(RESULT))
    assert build_evaluation_worker(dialogue.db).run_once()
    sent = json.loads(network.requests[0][1]["messages"][1]["content"])
    assert sent["turns"][0] == {
        "position": 1,
        "question": QUESTION,
        "semantic": "NO_RECOGNIZED_SPEECH",
        "transcript": None,
    }
    assert sent["turns"][1]["transcript"] == "之后的回应"


def test_rejects_malformed_frozen_facts_and_changed_persisted_asr(dialogue, tmp_path):
    sid = sealed(dialogue, worker(dialogue, tmp_path))
    with Session(dialogue.db) as session, session.no_autoflush:
        submission = session.get(Submission, sid)
        revision = _revision(session, submission)
        _, identities = dialogue_source(session, submission, revision)
        assert len(identities) == 2
        original = submission.inputs
        for damage in (
            "target",
            "missing",
            "order",
            "turn",
            "recording",
            "sha",
            "media",
            "evidence_id",
            "transcript",
            "entry",
            "revision",
            "attempt",
        ):
            bad = deepcopy(original)
            identity = submission.attempt_id
            turn = bad["turns"][0]
            if damage == "target":
                bad["target_rounds"] = True
            elif damage == "missing":
                bad["turns"].pop()
            elif damage == "order":
                bad["turns"].reverse()
            elif damage == "turn":
                turn["turn_id"] = bad["turns"][1]["turn_id"]
            elif damage == "recording":
                turn["recording_id"] = bad["turns"][1]["recording_id"]
            elif damage == "sha":
                turn["sha256"] = "0" * 64
            elif damage == "media":
                turn["media_type"] = "audio/ogg"
            elif damage == "evidence_id":
                turn["asr"]["evidence_id"] = bad["turns"][1]["asr"]["evidence_id"]
            elif damage == "transcript":
                turn["asr"]["transcript"] += " changed"
            elif damage == "entry":
                bad["paper_entry_id"] = str(uuid4())
            elif damage == "revision":
                bad["task_revision_id"] = str(uuid4())
            else:
                identity = uuid4()
            altered = SimpleNamespace(
                inputs=bad, session_task_id=submission.session_task_id, attempt_id=identity
            )
            with pytest.raises(InputIdentityConflict):
                dialogue_source(session, altered, revision)

        row = session.get(DialogueTurn, UUID(original["turns"][0]["turn_id"]))
        evidence = deepcopy(row.asr_evidence)
        evidence["result"]["payload"]["text"] = "changed after sealing"
        row.asr_evidence = evidence
        with pytest.raises(InputIdentityConflict):
            dialogue_source(session, submission, revision)


@pytest.mark.parametrize("dialogue", [1], indirect=True)
@pytest.mark.parametrize("key", ["recording_id", "original_sha256", "processing_id"])
def test_rejects_changed_qwen_processing_identity(dialogue, network, monkeypatch, key):
    sid = sealed(dialogue, runtime(dialogue, monkeypatch))
    with Session(dialogue.db) as session, session.no_autoflush:
        submission = session.get(Submission, sid)
        revision = _revision(session, submission)
        dialogue_source(session, submission, revision)
        row = session.get(DialogueTurn, UUID(submission.inputs["turns"][0]["turn_id"]))
        evidence = deepcopy(row.asr_evidence)
        evidence["result"]["payload"]["audio_evidence"][key] = "0" * 64
        row.asr_evidence = evidence
        with pytest.raises(InputIdentityConflict):
            dialogue_source(session, submission, revision)
