"""Who may open a livecode session: decided from the page the request comes from."""
from unittest.mock import patch

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from livecode_server.server import app

WELCOME = {"msgtype": "welcome", "message": "welcome to livecode"}


def site(headers=None, error=None):
    """Stands in for the site an origin points to."""
    def answer(request):
        if error:
            raise error
        return httpx.Response(200, headers=headers or {})

    def client(**kwargs):
        return AsyncClient(transport=httpx.MockTransport(answer), **kwargs)

    AsyncClient = httpx.AsyncClient
    return patch("livecode_server.server.httpx.AsyncClient", client)


def connect(origin):
    with TestClient(app).websocket_connect("/livecode", headers={"origin": origin}) as ws:
        return ws.receive_json()


def assert_refused(origin):
    with pytest.raises(WebSocketDisconnect):
        connect(origin)


def test_frappe_cloud_v2_address_is_welcome_without_asking_the_site():
    with site(error=AssertionError("the site was asked")):
        assert connect("https://acme.bom.frappe.cloud") == WELCOME


def test_frappe_cloud_v1_site_on_its_own_domain_is_welcome():
    with site({"server": "Frappe Cloud"}):
        assert connect("https://learn.acme.example") == WELCOME


def test_frappe_site_behind_another_proxy_is_welcome():
    with site({"server": "cloudflare", "x-frappe-request-id": "6f2c7482"}):
        assert connect("https://learn.acme.example") == WELCOME


def test_other_website_is_refused():
    with site({"server": "nginx"}):
        assert_refused("https://blog.example")


def test_address_that_only_looks_like_frappe_cloud_is_checked_like_any_other():
    with site({"server": "nginx"}):
        assert_refused("https://frappe.cloud.blog.example")
        assert_refused("https://blog.example/?x=.frappe.cloud")


def test_site_that_does_not_answer_is_refused():
    with site(error=httpx.ConnectTimeout("no answer")):
        assert_refused("https://learn.acme.example")


def test_origin_that_is_not_a_web_address_is_refused():
    assert_refused("file://")
    assert_refused("")
    assert_refused("https://[not-an-address")
