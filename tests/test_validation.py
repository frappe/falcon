"""A request that can not be run is answered with the reason, not with a crash."""
import json

import pytest
from starlette.testclient import TestClient

from livecode_server.msgtypes import ExecMessage
from livecode_server.server import app

LOCAL_ORIGIN = {"origin": "http://localhost:8000"}


@pytest.mark.parametrize("data", [
    [], "text", 1, {},
    {"runtime": 1, "code": ""},
    {"runtime": ["python"], "code": ""},
    {"runtime": "cobol", "code": ""},
    {"runtime": "python", "code": 1},
    {"runtime": "python", "code": "\ud800"},
    {"runtime": "python", "code": "", "command": "ls"},
    {"runtime": "python", "code": "", "command": [1]},
    {"runtime": "python", "code": "", "args": "x"},
    {"runtime": "python", "code": "", "env": ["A=1"]},
    {"runtime": "python", "code": "", "files": {"filename": "a"}},
    {"runtime": "python", "code": "", "files": ["a"]},
    {"runtime": "python", "code": "", "files": [{"filename": f"{i}", "contents": ""} for i in range(101)]},
    {"runtime": "python", "code": "", "files": [{"filename": "a"}]},
    {"runtime": "python", "code": "", "files": [{"contents": "a"}]},
])
def test_exec_answers_400(data):
    assert TestClient(app).post("/exec", content=json.dumps(data)).status_code == 400


@pytest.mark.parametrize("body", [b"", b"{", b"\xff", b"[" * 200000], ids=["empty", "cut off", "binary", "deep"])
def test_exec_answers_400_when_the_body_is_not_json(body):
    assert TestClient(app).post("/exec", content=body).status_code == 400


@pytest.mark.parametrize("headers, body", [
    ({"x-falcon-env": "NAME"}, b"1"),
    ({"x-falcon-args": "'open"}, b"1"),
    ({}, b"\xff"),
])
def test_runtime_exec_answers_400(headers, body):
    assert TestClient(app).post("/runtimes/python", content=body, headers=headers).status_code == 400


@pytest.mark.parametrize("message", [[], 1, {"msgtype": "exec", "runtime": 1, "code": ""}])
def test_session_answers_with_an_error(message):
    with TestClient(app).websocket_connect("/livecode", headers=LOCAL_ORIGIN) as ws:
        ws.receive_json()
        ws.send_json(message)
        assert ws.receive_json()["msgtype"] == "error"


def test_optional_fields_may_be_null_as_the_javascript_client_sends_them():
    message = ExecMessage({"runtime": "python", "code": None, "code_filename": None,
                           "files": None, "env": None, "command": None})
    assert (message.files, message.env, message.command) == ([], {}, None)
