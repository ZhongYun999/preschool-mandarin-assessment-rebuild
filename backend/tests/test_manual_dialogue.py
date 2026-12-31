import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_assessment_http import access
from test_dashscope_asr import body as asr_body
from test_dialogue_http import Api
from test_dialogue_providers import CONFIG, FINISHED, OPTIONS, configure
from test_dialogue_worker import retry
from test_manual_workbench import login_admin, prepare_login, workbench

pytest_plugins = ("test_dialogue_providers",)
pytestmark = pytest.mark.db_isolated
CREATE = "/dev/qa/sessions?mode=dialogue-real"
TASK = {
    "task_type": "dialogue",
    "prompt_text": "你最喜欢做什么？",
    "target_rounds": 2,
    "ai_followup_scope": "游戏",
}


@pytest.fixture
def local(db, tmp_path, monkeypatch):
    prepare_login(db, monkeypatch)
    monkeypatch.setenv("VNEXT_QA_TTS_CONFIG", json.dumps(CONFIG))
    for key, value in OPTIONS.items():
        monkeypatch.setenv("VNEXT_QA_ASR_" + key.upper(), value)
    app = workbench.create_app(db, tmp_path, paid_enabled=True)
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        client=("127.0.0.1", 12345),
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as client:
        login_admin(client)
        yield client


class Local(Api):
    def __init__(self, db, client, sid):
        self.db, self.client, self.sid = db, client, sid
        self.dev = f"/dev/qa/sessions/{sid}"
        self.headers = access(client.post(self.dev + "/token").json()["token"])
        self.root = f"/assessment/sessions/{sid}"
        self.tid = self.state()["session_task_id"]
        self.url = f"{self.root}/tasks/{self.tid}"
        self.aid = self.post("/attempt")["attempt_id"]
        self.turn = self.state()["dialogue"]["turn_id"]

    def run(self, code=200):
        response = self.client.post(
            self.dev + "/dialogue/run",
            params={"task_id": self.tid},
            json={"attempt_id": self.aid, "turn_id": self.turn},
        )
        assert response.status_code == code, response.text
        return response.json()

    def answer(self, key):
        p = self.play(key)
        assert self.client.get(p["audio_url"], headers=self.headers).content.startswith(b"RIFF")
        self.finish(p)
        r = self.record(key)
        assert self.upload(r).status_code == 200
        return r["recording_id"]


@pytest.mark.parametrize("guide", ["", "认真听。"])
def test_dialogue(local, db, guide):
    result = local.post("/dev/qa/sessions", json={**TASK, "guide_text": guide})
    assert result.status_code == 200, result.text
    a = Local(db, local, result.json()["session_id"])
    if guide:
        a.finish(a.play("guide", "GUIDE"))
    first = a.answer("first")
    assert [i["step"] for i in a.run()["steps"]] == [
        "PROCESSING_ASR",
        "GENERATING_QUESTION",
        "PREPARING_AUDIO",
    ]
    assert not a.run()["steps"]
    state = a.state()["dialogue"]
    assert state["turn_id"] != a.turn and state["question"] == "后来发生了什么？"
    a.turn = state["turn_id"]
    last = a.answer("last")
    assert len(a.run()["steps"]) == 1
    assert "FINISH_DIALOGUE" in a.state()["allowed_actions"]
    assert local.get(a.dev + "/diagnostics").json()["submission"] is None
    a.post("/submissions/dialogue", attempt_id=a.aid, finish_request_id="finish")
    diag = local.get(a.dev + "/diagnostics").json()
    assert [t["transcript"] for t in diag["history"]] == ["模拟回答"] * 2
    assert [t["recording_id"] for t in diag["submission"]["inputs"]["turns"]] == [first, last]
    assert first != last and "storage_ref" not in str(diag)
    a.redo()
    a.run(409)


def test_paid(local, db, network, monkeypatch):
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "0")
    assert local.post(CREATE, json=TASK).status_code == 403
    assert not network.tts
    body = {
        **TASK,
        "guide_text": "引导",
        "confirm_paid": True,
        "authorized_audio": True,
        "request_id": str(uuid4()),
    }
    result = local.post(CREATE, json=body)
    assert result.status_code == 200, result.text
    sid = result.json()["session_id"]
    assert network.tts
    network.tts.clear()
    assert local.post(CREATE, json=body).json()["session_id"] == sid
    assert not network.tts
    a = Local(db, local, sid)
    configure(a, "dashscope")
    a.finish(a.play("e", "GUIDE"))
    a.answer("first")
    other = Local(db, local, local.post("/dev/qa/sessions", json=TASK).json()["session_id"])
    other.aid = a.aid
    other.turn = a.turn
    other.run(409)
    assert local.get(a.dev + "/diagnostics").json()["mode"] == "dialogue-real"
    assert not network.requests
    network.responses["asr"] = httpx.Response(200, json=asr_body(""))
    assert len(a.run()["steps"]) == 1
    assert local.get(a.dev + "/diagnostics").json()["error"] == "ASR_UNCONFIRMED_EMPTY"
    assert "RETRY_DIALOGUE_STEP" in a.state()["allowed_actions"]
    assert not a.run()["steps"]
    network.responses.clear()
    retry(a)
    network.events = [bytes(320)]
    a.run()
    state = a.state()["dialogue"]
    assert state["error"] == "EXTERNAL_OUTCOME_UNKNOWN", state
    a.turn = state["turn_id"]
    assert not a.run()["steps"]
    retry(a, 409)
    retry(a, accept_unknown=True)
    network.events.append(FINISHED)
    assert len(a.run()["steps"]) == 1
    assert [kind for kind, _ in network.requests] == ["asr", "asr", "chat"]
    assert a.state()["dialogue"]["phase"] == "QUESTION_READY"
    a.answer("second")
    assert len(a.run()["steps"]) == 1
    assert "FINISH_DIALOGUE" in a.state()["allowed_actions"]


def test_disabled_by_default(db, tmp_path, monkeypatch):
    prepare_login(db, monkeypatch)
    app = workbench.create_app(db, tmp_path)
    with TestClient(
        app,
        base_url="http://127.0.0.1:8000",
        client=("127.0.0.1", 12345),
        headers={"Origin": "http://127.0.0.1:8000"},
    ) as client:
        login_admin(client)
        response = client.post(
            CREATE,
            json={
                **TASK,
                "request_id": str(uuid4()),
                "confirm_paid": True,
                "authorized_audio": True,
            },
        )
        assert response.status_code == 403
