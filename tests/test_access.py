"""Who may run code."""
import time
from unittest.mock import AsyncMock, patch

import jwt
import pytest
from starlette.testclient import TestClient

from livecode_server import config, server
from livecode_server.kernel import Kernel

KEY = "s3cret" * 6
FINISHED = {"msgtype": "exitstatus", "exitstatus": 0}


async def execute(self, msg):
    yield FINISHED


def post(path, **headers):
    """Returns the status, and whether the code was run."""
    with patch.object(Kernel, "execute", autospec=True, side_effect=execute) as run:
        response = TestClient(server.app).post(
            path, content='{"runtime": "python", "code": "1"}',
            headers={"content-type": "text/plain", **headers})
    return response.status_code, run.called


both = pytest.mark.parametrize("path", ["/exec", "/runtimes/python"])


@both
def test_other_website_is_refused(path):
    with patch.object(server, "is_allowed_origin", AsyncMock(return_value=False)):
        assert post(path, origin="https://blog.example") == (403, False)


@both
def test_api_key_is_required_once_configured(path):
    with patch.dict(config.CONFIG, api_key="s3cret"):
        assert post(path) == (401, False)
        assert post(path, authorization="Bearer wrong") == (401, False)
        assert post(path, origin="https://acme.bom.frappe.cloud") == (401, False)
        assert post(path, authorization="Bearer s3cret") == (200, True)


@pytest.mark.parametrize("key", ["", "change-me"])
def test_weak_api_key_stops_the_server_from_starting(key, tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text(f"api_key: {key}\n")
    monkeypatch.setenv("FALCON_CONFIG_FILE", str(path))
    with pytest.raises(ValueError, match="api_key must be a text"):
        config.read_config()


def run_in_session(token):
    """Returns the answer to a run on the websocket, from a page on a site Falcon does not know."""
    with patch.dict(config.CONFIG, api_key=KEY), patch.object(Kernel, "execute", execute), \
            patch.object(server, "is_allowed_origin", AsyncMock(return_value=False)), \
            TestClient(server.app).websocket_connect("/livecode") as ws:
        ws.receive_json()
        ws.send_json({"msgtype": "exec", "runtime": "python", "code": "1", "token": token})
        return ws.receive_json()


def test_session_with_a_token_may_run_code():
    assert run_in_session(jwt.encode({"exp": time.time() + 60}, KEY, algorithm="HS256")) == FINISHED


@pytest.mark.parametrize("token", [
    pytest.param(None, id="missing"),
    pytest.param("\ud800", id="not a token"),
    pytest.param(jwt.encode({}, KEY, algorithm="HS256"), id="never expires"),
    pytest.param(jwt.encode({"exp": time.time() + 3600}, "x" * 32, algorithm="HS256"), id="other key"),
])
def test_session_without_a_valid_token_is_refused(token):
    assert run_in_session(token) == {"msgtype": "error", "error": "a valid token is required"}
