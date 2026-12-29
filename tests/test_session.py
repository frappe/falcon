"""What a session does while a program runs."""
import asyncio
import json
from unittest.mock import patch

from livecode_server.kernel import Kernel
from livecode_server.server import app

EXEC = {"msgtype": "exec", "runtime": "python", "code": "1"}
STARTED = {"msgtype": "write", "file": "stdout", "data": "started"}
FINISHED = {"msgtype": "exitstatus", "exitstatus": 0}


def run_session(during_the_run):
    """Returns what a client gets that sends the given event while its program runs.

    Talks to the app directly, as TestClient cancels the session when it leaves.
    """
    received = []

    async def execute(self, msg):
        yield STARTED
        await asyncio.sleep(0.1)
        yield FINISHED

    async def session():
        events = asyncio.Queue()
        events.put_nowait({"type": "websocket.connect"})
        events.put_nowait({"type": "websocket.receive", "text": json.dumps(EXEC)})

        async def send(message):
            received.append(json.loads(message.get("text", "null")))
            if received[-1] == STARTED:
                events.put_nowait(during_the_run)
            if message["type"] == "websocket.close":
                events.put_nowait({"type": "websocket.disconnect", "code": 1000})

        scope = {"type": "websocket", "path": "/livecode", "query_string": b"",
                 "headers": [(b"origin", b"http://localhost:8000")]}
        await asyncio.wait_for(app(scope, events.get, send), 5)

    with patch.object(Kernel, "execute", execute):
        asyncio.run(session())
    assert STARTED in received
    return received


def test_run_is_stopped_when_the_client_disconnects():
    assert FINISHED not in run_session({"type": "websocket.disconnect", "code": 1001})


def test_message_during_a_run_does_not_stop_it():
    assert FINISHED in run_session({"type": "websocket.receive", "text": '{"msgtype": "ping"}'})


def test_exec_ends_only_after_the_cleanup_when_the_client_disconnects():
    cleaned_up = []

    async def clean_up():
        await asyncio.sleep(0.05)
        cleaned_up.append(True)

    async def execute(self, msg):
        try:
            yield STARTED
            await asyncio.Event().wait()
        finally:
            await asyncio.shield(clean_up())

    async def request():
        events = asyncio.Queue()
        events.put_nowait({"type": "http.request", "body": b'{"runtime": "python", "code": "1"}'})

        async def send(message):
            if message.get("body"):
                events.put_nowait({"type": "http.disconnect"})

        scope = {"type": "http", "method": "POST", "path": "/exec", "query_string": b"", "headers": []}
        await asyncio.wait_for(app(scope, events.get, send), 5)
        assert cleaned_up

    with patch.object(Kernel, "execute", execute):
        asyncio.run(request())
