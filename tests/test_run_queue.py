"""How many programs run at the same time."""
import asyncio
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from livecode_server import config, kernel, server
from livecode_server.kernel import Busy, RunQueue


@pytest.fixture(autouse=True)
def two_runs_and_two_waiting():
    with patch.dict(config.CONFIG, max_runs=2), patch.object(kernel, "WAITING_PER_RUN", 1):
        yield


async def start(queue, count):
    """Starts runs that end when their event is set."""
    ends = [asyncio.Event() for _ in range(count)]

    async def run(end):
        async with queue.turn():
            await end.wait()

    tasks = [asyncio.create_task(run(end)) for end in ends]
    await asyncio.sleep(0)
    return tasks, ends


def free_turns(queue):
    """Returns how many runs could start now."""
    return queue.free._value


def test_runs_wait_for_their_turn_and_the_rest_is_refused():
    async def scenario():
        queue = RunQueue()
        tasks, ends = await start(queue, 4)
        assert (free_turns(queue), queue.waiting) == (0, 2)
        with pytest.raises(Busy):
            async with queue.turn():
                pass

        ends[0].set()
        ends[2].set()  # it waited longest, so it runs before the last one
        await asyncio.gather(tasks[0], tasks[2])
        assert not tasks[3].done()

        for end in ends:
            end.set()
        await asyncio.gather(*tasks)
        assert (free_turns(queue), queue.waiting) == (2, 0)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_run_that_waits_too_long_is_refused():
    async def scenario():
        queue = RunQueue()
        tasks, ends = await start(queue, 3)
        with pytest.raises(Busy):
            await tasks[2]
        for end in ends:
            end.set()
        await asyncio.gather(*tasks[:2])
        assert (free_turns(queue), queue.waiting) == (2, 0)

    with patch.object(kernel, "WAIT_TIMEOUT", 0.05):
        asyncio.run(asyncio.wait_for(scenario(), 5))


def test_client_that_does_not_read_loses_its_turn():
    """Talks to the app directly, as TestClient always reads."""
    free_at_the_end = []

    async def endless(self, msg):
        try:
            while True:
                yield {"msgtype": "write", "file": "stdout", "data": "x"}
        finally:
            free_at_the_end.append(free_turns(queue))

    async def scenario():
        body = [{"type": "http.request", "body": b'{"runtime": "python", "code": "1"}'}]

        async def receive():
            return body.pop() if body else await asyncio.Event().wait()

        async def send(message):
            if message["type"] == "http.response.body":
                await asyncio.Event().wait()

        scope = {"type": "http", "method": "POST", "path": "/exec", "query_string": b"", "headers": []}
        with pytest.raises(TimeoutError):
            await server.app(scope, receive, send)
        assert free_at_the_end == [1], "the turn was given away before the run was over"
        assert free_turns(queue) == 2

    queue = RunQueue()
    with patch.object(kernel.Kernel, "execute", endless), patch.object(server, "run_queue", queue), \
            patch.object(kernel, "TURN_TIMEOUT", 0.05):
        asyncio.run(asyncio.wait_for(scenario(), 5))


@pytest.mark.parametrize("path", ["/exec", "/runtimes/python"])
def test_request_leaves_the_queue_with_its_client(path):
    async def scenario():
        await start(queue, 2)
        messages = [{"type": "http.disconnect"},
                    {"type": "http.request", "body": b'{"runtime": "python", "code": "1"}'}]

        async def receive():
            return messages.pop() if len(messages) > 1 else messages[0]

        async def send(message):
            pass

        scope = {"type": "http", "method": "POST", "path": path, "query_string": b"", "headers": []}
        await server.app(scope, receive, send)
        assert (free_turns(queue), queue.waiting) == (0, 0)

    queue = RunQueue()
    with patch.object(server, "run_queue", queue):
        asyncio.run(asyncio.wait_for(scenario(), 5))


def test_server_answers_that_it_is_busy():
    async def execute(self, msg):
        yield {"msgtype": "exitstatus", "exitstatus": 0}

    with patch.object(kernel.Kernel, "execute", execute), \
            patch.object(server.run_queue, "turn", side_effect=Busy):
        client = TestClient(server.app)
        response = client.post("/exec", json={"runtime": "python", "code": "1"})
        assert (response.status_code, response.headers["retry-after"]) == (503, "5")
        assert client.post("/runtimes/python", content="1").status_code == 503
        with client.websocket_connect("/livecode", headers={"origin": "http://localhost:8000"}) as ws:
            ws.receive_json()
            ws.send_json({"msgtype": "exec", "runtime": "python", "code": "1"})
            assert ws.receive_json() == {"msgtype": "error", "error": str(Busy())}


def test_runtimes_answers_that_the_run_took_too_long():
    with patch.object(kernel.Kernel, "execute", side_effect=TimeoutError):
        response = TestClient(server.app).post("/runtimes/python", content="1")
    assert response.status_code == 504


def test_max_runs_that_allows_no_run_stops_the_server_from_starting(tmp_path, monkeypatch):
    path = tmp_path / "config.yml"
    path.write_text("max_runs: 0\n")
    monkeypatch.setenv("FALCON_CONFIG_FILE", str(path))
    with pytest.raises(ValueError, match="max_runs must be a number"):
        config.read_config()
