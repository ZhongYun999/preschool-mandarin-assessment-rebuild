"""通过正式请求构造及 SDK 流事件验证真实适配器，不访问外网。"""

import json
import socket
from uuid import UUID

import dashscope
import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy.orm import Session
from test_dashscope_asr import body
from test_dialogue_http import GUIDE, QUESTION
from test_dialogue_worker import drain, retry, upload
from test_tts_worker import CONFIG, FINISHED, fake_client

from app.evaluation import provider_config
from app.media.dashscope_tts import TTSError
from app.task_types.dialogue import UNKNOWN
from app.task_types.dialogue_models import DialogueOperation, DialogueTurn
from app.task_types.dialogue_providers import build_worker, main

pytest_plugins = ("test_dialogue_http",)
OPTIONS = {"region": "cn-beijing", "workspace": "test-workspace"}


class Network:
    def __init__(self):
        self.requests = []
        self.events = [bytes(320), FINISHED]
        self.tts = {}
        self.tts_error = None
        self.responses = {}

    def handle(self, request):
        data = json.loads(request.content)
        kind = "asr" if data["model"] == "qwen3-asr-flash" else "chat"
        self.requests.append((kind, data))
        if kind in self.responses:
            response = self.responses[kind]
            if isinstance(response, Exception):
                raise response
            return response
        if kind == "asr":
            return httpx.Response(200, json={**body("小猫"), "private": "not-for-storage"})
        choice = {
            "finish_reason": "stop",
            "message": {
                "role": "assistant",
                "content": json.dumps({"next_question": "一样的问题？", "should_end": True}),
            },
        }
        if request.url.host == "api.deepseek.com":
            return httpx.Response(200, json={"choices": [choice]})
        return httpx.Response(200, json={"output": {"choices": [choice]}, "request_id": "reply"})


@pytest.fixture
def network(monkeypatch, tmp_path):
    net = Network()
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-asr-key")
    monkeypatch.setenv("VNEXT_LLM_PROVIDER_ENCRYPTION_KEY", Fernet.generate_key().decode())
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("current JSON prompt")
    monkeypatch.setenv("DIALOGUE_PROMPT_FILE", str(prompt))

    def block(*args, **kwargs):
        raise AssertionError("Unexpected network")

    monkeypatch.setattr(socket.socket, "connect", block)
    real = dashscope.Client

    def client(**kwargs):
        assert kwargs["max_retries"] == 0
        if "base_url" not in kwargs:
            return fake_client(net.events, net.tts, net.tts_error)(**kwargs)
        return real(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(net.handle)))

    monkeypatch.setattr(dashscope, "Client", client)
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda self, request: net.handle(request)
    )
    return net


def configure(api, provider):
    with Session(api.db) as db, db.begin():
        provider_config.save(
            db,
            provider=provider,
            model="qwen-plus" if provider == "dashscope" else "deepseek-flash",
            api_key="fake-llm-key",
            **(OPTIONS if provider == "dashscope" else {}),
        )


def runtime(a, monkeypatch):
    monkeypatch.setenv("RECORDING_ROOT", str(a.flow.upload[-1].root))
    monkeypatch.setenv("FIXED_AUDIO_ROOT", str(a.flow.audio.root))
    return build_worker(a.db, **OPTIONS, tts_config=CONFIG)


@pytest.mark.parametrize("provider", ["dashscope", "deepseek"])
def test_providers(guided, network, monkeypatch, provider):
    a = guided
    configure(a, provider)
    w = runtime(a, monkeypatch)
    upload(a)
    assert w.run_once()
    with Session(a.db) as db:
        answer = db.get(DialogueTurn, UUID(a.turn))
        result = answer.asr_evidence["result"]
        assert result["payload"]["request_id"] == "request-1"
        assert result["payload"]["text"] == "小猫"
        assert result["payload"]["audio_evidence"]["output"]["sample_rate"] == 16000
        assert all(k not in str(result) for k in ("not-for-storage", "fake-asr-key", "storage_ref"))
    w.prompt_file.write_text("new JSON prompt")
    drain(w)
    assert a.state()["dialogue"]["phase"] == "QUESTION_READY"
    assert network.tts["source"] == "一样的问题？"
    data = network.requests[1][1]
    messages = data.get("input", data)["messages"]
    assert messages[0] == {"role": "system", "content": "new JSON prompt"}
    assert GUIDE not in str(messages)
    assert json.loads(messages[1]["content"]) == {
        "history": [{"question": QUESTION, "asr_text": "小猫", "no_recognized_speech": False}],
        "ai_followup_scope": "scope",
    }
    upload(a)
    drain(w)
    assert a.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    assert [kind for kind, _ in network.requests] == ["asr", "chat", "asr"]


@pytest.mark.parametrize("api", [1], indirect=True)
def test_single_runtime_command(api, network, monkeypatch):
    runtime(api, monkeypatch)
    upload(api)
    monkeypatch.setattr("app.task_types.dialogue_providers.create_database_engine", lambda: api.db)
    monkeypatch.setattr(
        "sys.argv",
        [
            "dialogue_providers",
            api.aid,
            "--region",
            OPTIONS["region"],
            "--workspace",
            OPTIONS["workspace"],
            "--config-json",
            json.dumps(CONFIG),
        ],
    )
    main()
    assert api.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    assert len(network.requests) == 1 and not network.tts


@pytest.mark.parametrize(
    ("kind", "response", "error"),
    [
        ("asr", httpx.Response(200, json=body("")), "ASR_UNCONFIRMED_EMPTY"),
        ("asr", httpx.Response(200, json={}), UNKNOWN),
        ("asr", httpx.Response(429, json={"code": "Throttling"}), "ASR_RATE_LIMIT"),
        ("asr", httpx.ReadTimeout("timeout"), UNKNOWN),
        ("asr", httpx.Response(500), UNKNOWN),
        ("chat", httpx.Response(402), "LLM_QUOTA"),
        ("chat", httpx.Response(429), "LLM_RATE_LIMIT"),
        ("chat", httpx.Response(200, json={}), UNKNOWN),
        ("chat", httpx.Response(503), UNKNOWN),
        ("chat", httpx.ReadError("disconnected"), UNKNOWN),
    ],
)
def test_failure(api, network, monkeypatch, kind, response, error):
    if error == UNKNOWN:
        monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "2")
    network.responses[kind] = response
    configure(api, "deepseek")
    w = runtime(api, monkeypatch)
    upload(api)
    drain(w)
    with Session(api.db) as db:
        assert db.get(DialogueOperation, UUID(api.aid)).error == error
    assert api.state()["dialogue"]["checkpoint"] == ("A" if kind == "asr" else "B")
    assert [k for k, _ in network.requests].count(kind) == 1
    assert not network.tts


def test_interrupted_tts(api, network, monkeypatch):
    monkeypatch.setenv("DIALOGUE_AUTOMATIC_RETRIES", "2")
    configure(api, "dashscope")
    network.events = [bytes(320)]
    w = runtime(api, monkeypatch)
    upload(api)
    drain(w)
    state = api.state()["dialogue"]
    assert state["error"] == UNKNOWN and state["question"] == "一样的问题？"
    api.turn = state["turn_id"]
    retry(api, 409)
    network.events.append(FINISHED)
    retry(api, accept_unknown=True)
    drain(w)
    assert api.state()["dialogue"]["phase"] == "QUESTION_READY"
    assert len(network.requests) == 2


def test_missing_configuration(api, network, monkeypatch):
    w = runtime(api, monkeypatch)
    upload(api)
    drain(w)
    with Session(api.db) as db:
        assert db.get(DialogueOperation, UUID(api.aid)).error == "LLM_CONFIGURATION_UNAVAILABLE"
    assert len(network.requests) == 1 and not network.tts
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(TTSError, match="missing_credentials"):
        runtime(api, monkeypatch)
    monkeypatch.delenv("DIALOGUE_PROMPT_FILE")
    with pytest.raises(ValueError, match="prompt"):
        runtime(api, monkeypatch)


@pytest.mark.parametrize("api", [3], indirect=True)
def test_current_provider_and_full_history(api, network, monkeypatch):
    w = runtime(api, monkeypatch)
    for provider in ("dashscope", "deepseek"):
        configure(api, provider)
        upload(api)
        drain(w)
        assert api.state()["dialogue"]["question"] == "一样的问题？"
    first, second = [data for kind, data in network.requests if kind == "chat"]
    assert first["model"] == "qwen-plus" and second["model"] == "deepseek-flash"
    history = json.loads(second["messages"][1]["content"])["history"]
    assert [t["question"] for t in history] == [QUESTION, "一样的问题？"]
    assert [t["asr_text"] for t in history] == ["小猫", "小猫"]
    upload(api)
    drain(w)
    assert api.state()["dialogue"]["phase"] == "READY_TO_FINISH"
    assert len(network.requests) == 5


def test_tts_quota(api, network, monkeypatch):
    configure(api, "deepseek")
    network.events = []
    network.tts_error = dashscope.errors.RateLimitError("private", code="insufficient_quota")
    upload(api)
    w = runtime(api, monkeypatch)
    drain(w)
    with Session(api.db) as db:
        assert db.get(DialogueOperation, UUID(api.aid)).error == "TTS_QUOTA"
    assert api.state()["dialogue"]["question"] == "一样的问题？"
