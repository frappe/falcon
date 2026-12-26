"""A filename that points outside the run directory is refused before a container starts."""
import pytest
from starlette.testclient import TestClient

from livecode_server.server import app

BAD_FILENAMES = ["../x.py", "/tmp/x.py", "a/b.py", "..", "x\0.py", ["x.py"]]


@pytest.mark.parametrize("filename", BAD_FILENAMES)
@pytest.mark.parametrize("as_code", [True, False])
def test_exec_answers_400(filename, as_code):
    data = {"runtime": "python", "code": "1"}
    if as_code:
        data["code_filename"] = filename
    else:
        data["files"] = [{"filename": filename, "contents": ""}]
    response = TestClient(app).post("/exec", json=data)
    assert response.status_code == 400
    assert response.text.startswith("invalid filename")


def test_runtime_exec_answers_400():
    response = TestClient(app).post("/runtimes/python", files=[("../x.py", ("x.py", "1"))])
    assert response.status_code == 400


def test_session_answers_with_an_error():
    with TestClient(app).websocket_connect("/livecode", headers={"origin": "http://localhost:8000"}) as ws:
        ws.receive_json()
        ws.send_json({"msgtype": "exec", "runtime": "python", "code": "1", "code_filename": "../x.py"})
        assert ws.receive_json() == {"msgtype": "error", "error": "invalid filename: '../x.py'"}
