"""Offline coverage of iFlytek streaming ISE and durable Repetition execution."""

import base64
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import test_repetition_http as common
import websocket
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.evaluation import iflytek_ise as ise
from app.evaluation.models import EvaluationDiagnosticEvidence, EvaluationJob, RawEvaluation
from app.evaluation.worker import AdapterResult
from app.media.audio_inspection import AudioTools
from app.media.audio_normalization import AudioSpec
from app.papers.paper import EvaluationPlan
from app.scoring.plugins.trial_2026.task_scores import score_repetition
from app.scoring.registry import PRODUCTION_REGISTRY, EvaluationContract
from app.sessions.submission import Submission
from app.workers.background import build_evaluation_worker

pytest_plugins = ("test_repetition_http",)


class FakeSocket:
    def __init__(self, response):
        self.response, self.sent, self.closed = response, [], False

    def send(self, value):
        self.sent.append(json.loads(value))

    def recv(self):
        if self.response == "provider_error":
            return json.dumps({"code": 10001, "message": "fixture error"})
        if not self.sent or self.sent[-1]["business"].get("aus") != 4:
            raise websocket.WebSocketTimeoutException("no message yet")
        if self.response == "timeout":
            raise TimeoutError("offline timeout")
        return self.response

    def settimeout(self, timeout):
        pass

    def close(self):
        self.closed = True


def test_signature_contains_expected_host_and_time():
    url = ise.signed_url(
        "fixture-key", "fixture-secret", datetime(2020, 12, 22, 6, 29, 31, tzinfo=UTC)
    )
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    assert parsed.scheme == "wss" and parsed.hostname == ise.HOST and parsed.path == ise.PATH
    assert query["date"] == ["Tue, 22 Dec 2020 06:29:31 GMT"]
    auth = base64.b64decode(query["authorization"][0]).decode()
    assert 'api_key="fixture-key"' in auth and 'headers="host date request-line"' in auth
    assert 'signature="tGKpA/wPww/Xiy0nmTPBOO88BP8MtUUwVplnvslp6X4="' in auth


def parameters(category, *, group="pupil", grade=None, ffmpeg="test", ffprobe="test"):
    spec = AudioSpec("wav", "pcm_s16le", 16000, 1, "ise-test", ffmpeg, ffprobe)
    return {"category": category, "group": group, "grade": grade, "audio_spec": asdict(spec)}


@pytest.mark.parametrize(
    ("category", "group", "grade", "valid"),
    [
        ("read_word", "pupil", None, True),
        ("read_word", "adult", None, True),
        ("read_word", "youth", None, True),
        ("read_word", "pupil", "", False),
        ("read_word", "pupil", "junior", False),
        ("read_sentence", "adult", None, True),
        ("read_sentence", "pupil", "junior", True),
        ("read_sentence", "youth", "senior", False),
        ("read_sentence", "pupil", "", False),
        ("read_syllable", "pupil", None, False),
        ("read_chapter", "pupil", None, False),
    ],
)
def test_category_parameters(category, group, grade, valid):
    assert ise.valid_parameters(parameters(category, group=group, grade=grade)) is valid


def response_xml(category, attributes, details=""):
    # Synthetic streaming envelope based on the documented Chinese ISE node hierarchy.
    return (
        f"<xml_result><{category}><rec_paper>"
        f"<{category} {attributes}>{details}</{category}>"
        f"</rec_paper></{category}></xml_result>"
    )


def test_read_word_total_and_details():
    xml = response_xml(
        "read_word",
        'total_score="92.5112" phone_score="95" tone_score="90"',
        '<sentence total_score="11"><word total_score="22"><syll total_score="33">'
        '<phone total_score="44" perr_msg="3"/></syll></word></sentence>',
    )
    result = ise.parse_xml(xml, category="read_word")
    assert result["scores"] == dict.fromkeys(ise.SCORES) | {
        "total_score": 92.5112,
        "phone_score": 95.0,
        "tone_score": 90.0,
    }
    assert [item["level"] for item in result["details"]] == ["sentence", "word", "syll", "phone"]
    assert result["details"][-1]["attributes"]["perr_msg"] == "3"
    assert result["xml"] == xml


@pytest.mark.parametrize(
    "xml",
    [
        response_xml("read_sentence", 'total_score="80"'),
        response_xml("read_word", "", '<sentence total_score="80"/>'),
        response_xml("read_word", 'total_score=""'),
        response_xml("read_word", 'total_score="invalid"'),
        response_xml("read_word", 'total_score="NaN"'),
        response_xml("read_word", 'total_score="Infinity"'),
        response_xml("read_word", 'total_score="80" tone_score="NaN"'),
        '<xml_result><read_word total_score="80"/></xml_result>',
        (
            '<xml_result><read_word><rec_paper><sentence total_score="80"/>'
            "</rec_paper></read_word></xml_result>"
        ),
        (
            '<xml_result><read_word><rec_paper><read_word total_score="80"/>'
            '<read_word total_score="90"/></rec_paper></read_word></xml_result>'
        ),
        (
            '<xml_result><read_word><rec_paper><read_word total_score="80"/>'
            '<read_sentence total_score="90"/></rec_paper></read_word></xml_result>'
        ),
        (
            '<xml_result><read_word total_score="90"><rec_paper>'
            '<read_word total_score="80"/></rec_paper></read_word></xml_result>'
        ),
        (
            "<xml_result><read_sentence/><read_word><rec_paper>"
            '<read_word total_score="80"/></rec_paper></read_word></xml_result>'
        ),
        (
            '<xml_result><read_sentence><rec_paper><read_word total_score="80"/>'
            "</rec_paper></read_sentence></xml_result>"
        ),
    ],
)
def test_read_word_requires_unambiguous_matching_total(xml):
    with pytest.raises(ValueError, match="Invalid ISE response"):
        ise.parse_xml(xml, category="read_word")


@pytest.mark.parametrize("category", ["read_word", "read_sentence"])
@pytest.mark.parametrize(
    ("total", "valid"),
    [
        (0, True),
        (100, True),
        (-1, False),
        (101, False),
        (float("nan"), False),
        (float("inf"), False),
    ],
)
def test_successful_total_score_range(category, total, valid):
    xml = response_xml(category, f'total_score="{total}"')
    if valid:
        assert ise.parse_xml(xml, category=category)["scores"]["total_score"] == total
    else:
        with pytest.raises(ValueError, match="Invalid ISE response"):
            ise.parse_xml(xml, category=category)


@pytest.mark.parametrize("category", ["read_word", "read_sentence"])
@pytest.mark.parametrize(
    ("total", "valid"),
    [
        (0, True),
        (100, True),
        (-1, False),
        (101, False),
        (float("nan"), False),
        (float("inf"), False),
    ],
)
def test_validate_result_requires_valid_total_score(category, total, valid):
    params = parameters(category)
    xml = response_xml(category, 'total_score="80"')
    payload = ise.parse_xml(xml, category=category)
    payload["scores"]["total_score"] = total
    payload["audio_evidence"] = {}
    payload["request"] = {
        "category": category,
        "group": "pupil",
        "grade": None,
        "protocol_version": "iflytek-ise-streaming-v2",
    }
    result = AdapterResult(payload=payload, provider="iflytek", model=ise.MODEL, engine_version="1")
    assert (
        ise.IseRepetition(None, None, None).validate_result(result, {"parameters": params}) is valid
    )


@pytest.mark.parametrize("category", ["read_word", "read_sentence"])
@pytest.mark.parametrize(
    "scenario",
    [
        "ready",
        "zero",
        "optional",
        "below_range",
        "above_range",
        "rejected",
        "rejected_nonfinite",
        "exception",
        "wrong_category",
        "invalid",
        "timeout",
        "provider_error",
    ],
)
def test_repetition_to_ise_worker(db, client, repetition, monkeypatch, category, scenario):
    tools = AudioTools()
    grade = None if category == "read_word" else "junior"
    params = parameters(
        category, grade=grade, ffmpeg=tools.version(), ffprobe=tools.version(probe=True)
    )
    requirement = {"source": ise.SOURCE, "version": ise.VERSION, "parameters": params}
    assert PRODUCTION_REGISTRY.valid_plan("repetition", [requirement])
    assert not PRODUCTION_REGISTRY.valid_plan("qa", [requirement])
    base_plugin = common.RepetitionPlugin

    class Plugin(base_plugin):
        def __init__(self, required=False):
            super().__init__(False)
            self.evaluation_requirements["repetition"] = (requirement,)

    contract = EvaluationContract(
        ise.SOURCE, ise.VERSION, frozenset({"repetition"}), ise.valid_parameters, False
    )
    monkeypatch.setattr(common, "RepetitionPlugin", Plugin)
    monkeypatch.setattr(common, "EvaluationContract", lambda *args: contract)
    for name, value in (
        ("IFLYTEK_ISE_APP_ID", "fixture-app-01"),
        ("IFLYTEK_ISE_API_KEY", "fixture-key-01"),
        ("IFLYTEK_ISE_API_SECRET", "fixture-secret-01"),
    ):
        monkeypatch.setenv(name, value)
    flow = repetition(required=True)
    attempt = common.start_ready(client, flow, replay=2)
    recording = common.start_rec(client, flow, attempt).json()["recording_id"]
    assert common.upload(client, flow, attempt, recording).status_code == 200
    submission = common.submit_http(client, flow, attempt, recording).json()["submission_id"]
    expected_total = {"zero": 0, "below_range": -1, "above_range": 101}.get(scenario, 88.5)
    xml = response_xml(
        category,
        f'total_score="{expected_total}" is_rejected="false" except_info="0" accuracy_score="91"',
        '<sentence total_score="12"><word content="a"><syll perr_msg="1"/></word></sentence>',
    )
    if scenario in ("rejected", "rejected_nonfinite"):
        xml = xml.replace('is_rejected="false"', 'is_rejected="true"').replace(
            'except_info="0"', 'except_info="28676"'
        )
        if scenario == "rejected_nonfinite":
            xml = xml.replace('total_score="88.5"', 'total_score="NaN"')
    if scenario == "exception":
        xml = xml.replace('except_info="0"', 'except_info="28676"').replace(
            'total_score="88.5"', 'total_score="101"'
        )
    elif scenario == "wrong_category":
        other = "read_word" if category == "read_sentence" else "read_sentence"
        xml = xml.replace(category, other)
    elif scenario == "optional":
        xml = xml.replace(' accuracy_score="91"', "")
    elif scenario == "invalid":
        xml = "<not-xml"
    response = json.dumps(
        {"code": 0, "data": {"status": 2, "data": base64.b64encode(xml.encode()).decode()}}
    )
    ws = FakeSocket(scenario if scenario in ("timeout", "provider_error") else response)
    monkeypatch.setenv("RECORDING_ROOT", str(flow["store"].root))
    monkeypatch.setattr(websocket, "create_connection", lambda *args, **kwargs: ws)
    worker = build_evaluation_worker(db)
    worker.registry = flow["registry"]
    assert worker.run_once()
    with Session(db) as session:
        job = session.scalars(
            select(EvaluationJob).where(EvaluationJob.submission_id == submission)
        ).one()
        plan = session.get(EvaluationPlan, job.paper_entry_id)
        assert plan.requirements == [requirement]
        assert job.requirement == plan.requirements[0]
        raw = session.scalars(select(RawEvaluation).where(RawEvaluation.job_id == job.job_id)).one()
        expected = {
            "ready": "READY",
            "zero": "READY",
            "optional": "READY",
            "below_range": "INVALID",
            "above_range": "INVALID",
            "rejected": "FAILED",
            "rejected_nonfinite": "FAILED",
            "exception": "FAILED",
            "wrong_category": "INVALID",
            "invalid": "INVALID",
            "timeout": "UNKNOWN",
            "provider_error": "FAILED",
        }[scenario]
        assert job.status == raw.status == expected
        if expected == "INVALID":
            assert raw.payload is None and raw.error_code == "INVALID_RESULT"
        if expected == "READY":
            assert raw.payload["scores"]["total_score"] == expected_total
            assert raw.payload["scores"]["accuracy_score"] == (
                None if scenario == "optional" else 91
            )
            assert raw.payload["request"] == {
                "category": category,
                "group": "pupil",
                "grade": grade,
                "protocol_version": "iflytek-ise-streaming-v2",
            }
            assert (raw.provider, raw.model, raw.engine_version) == (
                "iflytek",
                ise.MODEL,
                ise.VERSION,
            )
            assert raw.payload["xml"] == xml
            assert raw.input_refs["dependencies"]["recording_id"] == recording
            assert (
                raw.payload["audio_evidence"]["original_sha256"]
                == (raw.input_refs["dependencies"]["sha256"])
            )
            frozen_submission = session.get(Submission, job.submission_id)
            result = score_repetition(
                {"task_type": "repetition"},
                [{"requirement": plan.requirements[0], "payload": raw.payload}],
                frozen_submission.inputs,
            )
            assert result["replay_count"] == 2
            assert result["score"] == (0 if scenario == "zero" else 3.93)
        if scenario in ("rejected", "rejected_nonfinite", "exception"):
            assert raw.payload is None and raw.error_code == "ISE_REJECTED"
            evidence = session.get(EvaluationDiagnosticEvidence, raw.evaluation_id).evidence
            assert (
                evidence["is_rejected"] is (scenario != "exception")
                and evidence["except_info"] == "28676"
                and evidence["xml"] == xml
            )
        if scenario == "provider_error":
            assert raw.error_code == "ISE_PROVIDER_ERROR"
            diagnostic = session.get(EvaluationDiagnosticEvidence, raw.evaluation_id).evidence
            assert diagnostic["provider_code"] == 10001
            assert diagnostic["request"]["protocol_version"] == "iflytek-ise-streaming-v2"
    assert ws.closed
    assert ws.sent[0]["business"]["text"] == "\ufefffrozen target"
    assert ws.sent[0]["business"]["category"] == category
    assert ws.sent[0]["business"]["group"] == "pupil"
    if category == "read_word":
        assert "grade" not in ws.sent[0]["business"]
    else:
        assert ws.sent[0]["business"]["grade"] == grade
    if scenario == "provider_error":
        assert len(ws.sent) == 1
    else:
        assert ws.sent[1]["business"]["aus"] == 1 and ws.sent[-1]["business"]["aus"] == 4


def test_published_sample_and_unsafe_xml():
    sample = (Path(__file__).parent / "fixtures" / "iflytek_ise_read_sentence.xml").read_text(
        encoding="utf-8"
    )
    result = ise.parse_xml(sample)
    assert ise.parse_xml(sample, category="read_sentence") == result
    assert ise.parse_xml('<read_sentence total_score="0"/>')["scores"]["total_score"] == 0
    assert result["scores"]["total_score"] == 92.5112
    assert result["scores"]["tone_score"] == 100
    assert any(
        item["level"] == "syll" and item["attributes"].get("dp_message") == "32"
        for item in result["details"]
    )
    with pytest.raises(ValueError, match="Invalid ISE response"):
        ise.parse_xml('<!DOCTYPE x [<!ENTITY xxe SYSTEM "urn:fixture:external">]><x>&xxe;</x>')
