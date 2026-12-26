"""What a session does while a program runs."""
import asyncio
import json
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from livecode_server.kernel import Kernel
from livecode_server.server import app

EXEC = {"msgtype": "exec", "runtime": "python", "code": "1"}
STARTED = {"msgtype": "write", "file": "stdout", "data": "started"}


def connect():
    return TestClient(app).websocket_connect("/livecode", headers={"origin": "http://localhost:8000"})


def test_silent_run_is_stopped_when_the_client_disconnects():
    """Talks to the app directly, as TestClient cancels the session when it leaves."""
    outcome = []

    async def silent(self, msg):
        yield STARTED
        try:
            await asyncio.sleep(0.5)
            outcome.append("ran to its end")
        except asyncio.CancelledError:
            outcome.append("stopped")
            raise

    async def run():
        from_client = asyncio.Queue()
        scope = {"type": "websocket", "path": "/livecode", "query_string": b"",
                 "headers": [(b"origin", b"http://localhost:8000")]}
        from_client.put_nowait({"type": "websocket.connect"})
        from_client.put_nowait({"type": "websocket.receive", "text": json.dumps(EXEC)})

        async def send(message):
            if "started" in message.get("text", ""):
                from_client.put_nowait({"type": "websocket.disconnect", "code": 1001})

        await app(scope, from_client.get, send)

    with patch.object(Kernel, "execute", silent):
        asyncio.run(asyncio.wait_for(run(), 5))
    assert outcome == ["stopped"]


def test_message_during_a_run_does_not_stop_it():
    async def slow(self, msg):
        yield STARTED
        await asyncio.sleep(0.1)
        yield {"msgtype": "exitstatus", "exitstatus": 0}

    with patch.object(Kernel, "execute", slow), connect() as ws:
        ws.receive_json()
        ws.send_json(EXEC)
        assert ws.receive_json() == STARTED
        ws.send_json({"msgtype": "ping"})
        assert ws.receive_json() == {"msgtype": "exitstatus", "exitstatus": 0}


def test_error_during_a_run_is_not_hidden():
    async def broken(self, msg):
        raise RuntimeError("docker is down")
        yield

    with patch.object(Kernel, "execute", broken), pytest.raises(RuntimeError, match="docker is down"):
        with connect() as ws:
            ws.receive_json()
            ws.send_json(EXEC)
            ws.receive_json()
