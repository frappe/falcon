"""Who may run code through the HTTP endpoints."""
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from livecode_server import config, server
from livecode_server.kernel import Kernel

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
