"""Who may open a livecode session: decided from the page the request comes from."""
import asyncio
import socket
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from livecode_server import config, origin
from livecode_server.server import app

WELCOME = {"msgtype": "welcome", "message": "welcome to livecode"}


@contextmanager
def site(headers=None, error=None, address="93.184.215.14"):
    """Stands in for the site an origin points to, and yields the requests it got."""
    requests = []

    async def getaddrinfo(self, host, port, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    def answer(request):
        requests.append(request)
        if error:
            raise error
        return httpx.Response(200, headers=headers or {})

    def client(**kwargs):
        return AsyncClient(transport=httpx.MockTransport(answer), **kwargs)

    AsyncClient = httpx.AsyncClient
    with patch.object(httpx, "AsyncClient", client), \
            patch.object(asyncio.BaseEventLoop, "getaddrinfo", getaddrinfo):
        yield requests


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


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "::ffff:127.0.0.1", "0.0.0.0"])
def test_site_on_a_private_address_is_never_contacted(address):
    with site({"server": "Frappe Cloud"}, address=address) as requests:
        assert_refused("https://learn.acme.example")
    assert requests == []


def test_site_is_asked_at_the_address_that_was_checked():
    with site({"server": "Frappe Cloud"}) as requests:
        connect("https://learn.acme.example:8443")
    request, = requests
    assert str(request.url) == "https://93.184.215.14:8443/"
    assert request.headers["host"] == "learn.acme.example:8443"
    assert request.extensions["sni_hostname"] == "learn.acme.example"


@pytest.mark.parametrize("address", [
    "http://blog.example:8000",
    "http://blog.example:8080",
    "https://falcon.frappe.io.blog.example",
    "https://blog.example/falcon.frappe.io",
    "http://localhost.blog.example",
])
def test_address_that_only_looks_trusted_is_checked_like_any_other(address):
    with site({"server": "nginx"}):
        assert_refused(address)


@pytest.mark.parametrize("address", [
    "http://localhost:8000", "http://lms.localhost:8080", "http://lms.test:8000",
    "http://127.0.0.1:8010", "http://192.168.1.4:8000", "https://falcon.frappe.io",
])
def test_local_development_and_the_demo_are_welcome_without_asking_the_site(address):
    with site(error=AssertionError("the site was asked")):
        assert connect(address) == WELCOME


def test_configured_origin_is_welcome():
    with patch.dict(config.CONFIG, allowed_origins=["https://learn.internal.example"]), site(address="10.0.0.5"):
        assert connect("https://learn.internal.example") == WELCOME


def test_next_address_is_tried_when_one_does_not_connect():
    async def addresses(host):
        return ["2606:4700::1", "93.184.215.14"]

    def answer(request):
        if ":" in request.url.host:
            raise httpx.ConnectError("no route")
        return httpx.Response(200, headers={"server": "Frappe Cloud"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    with patch.object(origin, "get_public_addresses", addresses), patch.object(httpx, "AsyncClient", return_value=client):
        assert connect("https://learn.acme.example") == WELCOME


def test_endless_response_body_is_not_read():
    """A site that streams without end must not fill the memory."""
    async def run():
        sent = 0

        async def answer(reader, writer):
            nonlocal sent
            writer.write(b"HTTP/1.1 200 OK\r\nx-frappe-request-id: 1\r\n\r\n")
            try:
                while sent < 50_000_000:
                    writer.write(b"x" * 100_000)
                    await writer.drain()
                    sent += 100_000
            except ConnectionError:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        with patch.object(origin, "is_public", return_value=True):
            headers = await origin.get_site_headers("http", "127.0.0.1", port)
        server.close()
        return headers, sent

    headers, sent = asyncio.run(asyncio.wait_for(run(), 10))
    assert "x-frappe-request-id" in headers
    assert sent < 50_000_000
