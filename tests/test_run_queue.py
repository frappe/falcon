"""How many programs run at the same time."""
import asyncio
from unittest.mock import patch

import httpx
import pytest
from starlette.testclient import TestClient

from livecode_server import config, kernel, server
from livecode_server.kernel import Busy, RunQueue


@pytest.fixture(autouse=True)
def two_runs():
    with patch.dict(config.CONFIG, max_runs=2):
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


def test_runs_wait_for_their_turn_and_the_rest_is_refused():
    async def scenario():
        queue = RunQueue()
        tasks, ends = await start(queue, 4)
        assert (queue.running, len(queue.waiting)) == (2, 2)
        with pytest.raises(Busy):
            async with queue.turn():
                pass

        ends[0].set()
        await tasks[0]
        assert (queue.running, len(queue.waiting)) == (2, 1)

        for end in ends:
            end.set()
        await asyncio.gather(*tasks)
        assert (queue.running, len(queue.waiting)) == (0, 0)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_run_that_gives_up_loses_no_turn():
    async def scenario():
        queue = RunQueue()
        tasks, ends = await start(queue, 4)
        tasks[2].cancel()  # while it waits
        ends[0].set()      # gives its turn to the last one ...
        await tasks[0]
        tasks[3].cancel()  # ... which is gone before it can use it
        await asyncio.wait(tasks[2:])
        ends[1].set()
        await tasks[1]
        assert (queue.running, len(queue.waiting)) == (0, 0)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_run_that_gives_up_while_another_ends_loses_no_turn():
    async def scenario():
        queue = RunQueue()
        tasks, ends = await start(queue, 3)
        ends[0].set()
        tasks[2].cancel()
        await asyncio.wait([tasks[0], tasks[2]])
        ends[1].set()
        await tasks[1]
        assert (queue.running, len(queue.waiting)) == (0, 0)

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_every_request_of_a_burst_gets_a_whole_answer():
    async def run(self, msg):
        await asyncio.sleep(0.05)
        yield {"msgtype": "write", "file": "stdout", "data": "done"}

    async def burst():
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://falcon") as client:
            data = {"runtime": "python", "code": "1"}
            return await asyncio.gather(*[client.post("/exec", json=data) for _ in range(10)])

    with patch.object(kernel.Kernel, "execute", run), patch.object(server, "run_queue", RunQueue()):
        responses = asyncio.run(asyncio.wait_for(burst(), 5))
    assert sorted(r.status_code for r in responses) == [200] * 4 + [503] * 6
    assert [r.text for r in responses if r.status_code == 200] == ["done"] * 4


def test_server_answers_that_it_is_busy():
    queue = RunQueue()
    queue.running = 2
    queue.waiting.extend([None, None])
    with patch.object(server, "run_queue", queue):
        client = TestClient(server.app)
        response = client.post("/exec", json={"runtime": "python", "code": "1"})
        assert (response.status_code, response.headers["retry-after"]) == (503, "5")
        assert client.post("/runtimes/python", content="1").status_code == 503
        with client.websocket_connect("/livecode", headers={"origin": "http://localhost:8000"}) as ws:
            ws.receive_json()
            ws.send_json({"msgtype": "exec", "runtime": "python", "code": "1"})
            assert ws.receive_json()["msgtype"] == "error"
