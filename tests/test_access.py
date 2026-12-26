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
def test_frappe_site_and_programs_without_an_origin_are_welcome(path):
    assert post(path, origin="https://acme.bom.frappe.cloud") == (200, True)
    assert post(path) == (200, True)


@both
def test_api_key_is_required_once_configured(path):
    with patch.dict(config.CONFIG, api_key="s3cret"):
        assert post(path) == (401, False)
        assert post(path, authorization="Bearer wrong") == (401, False)
        assert post(path, origin="https://acme.bom.frappe.cloud") == (401, False)
        assert post(path, authorization="Bearer s3cret") == (200, True)
