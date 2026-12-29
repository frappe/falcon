"""A request that can not be run is answered with the reason, not with a crash."""
import pytest
from starlette.testclient import TestClient

from livecode_server.msgtypes import ExecMessage
from livecode_server.server import MAX_REQUEST, app


@pytest.mark.parametrize("reason, data", [
    ("unknown runtime", {"runtime": "cobol"}),
    ("command must be a list", {"runtime": "python", "command": [1]}),
    ("null character", {"runtime": "python", "env": {"NAME": "\0"}}),
    ("invalid filename", {"runtime": "python", "code_filename": "../x.py"}),
    ("invalid filename", {"runtime": "python", "code_filename": "x" * 300}),
    ("invalid filename", {"runtime": "python", "files": [{"filename": "..", "contents": ""}]}),
    ("at most 100 files", {"runtime": "python", "files": [{"filename": "x", "contents": ""}] * 101}),
])
def test_exec_answers_400_with_the_reason(reason, data):
    response = TestClient(app).post("/exec", json=data)
    assert response.status_code == 400
    assert reason in response.text


def test_optional_fields_may_be_null_as_the_javascript_client_sends_them():
    message = ExecMessage({"runtime": "python", "code": None, "code_filename": None,
                           "files": None, "env": None, "command": None})
    assert (message.files, message.env, message.command) == ([], {}, None)


@pytest.mark.parametrize("path", ["/exec", "/runtimes/python"])
def test_request_that_is_too_large_is_refused(path):
    chunks = (b"x" * 100_000 for _ in range(MAX_REQUEST // 100_000 + 1))
    assert TestClient(app).post(path, content=chunks).status_code == 413
