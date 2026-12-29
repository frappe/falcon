"""How the kernel bounds and cleans up a run, without needing docker."""
import asyncio
import os
from unittest.mock import AsyncMock, patch

import pytest

from livecode_server import kernel
from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage

KILLED = {"msgtype": "exitstatus", "exitstatus": 137}
TOO_LONG = {"msgtype": "write", "file": "stderr", "data": "\nStopped: the program ran too long.\n"}


class FakeContainer:
    """Prints the given chunks, then runs until it is killed, unless it has an exit status."""
    id = "fake"

    def __init__(self, chunks=(), failed_kills=0, exit_status=None):
        self.chunks = chunks
        self.failed_kills = failed_kills
        self.start = AsyncMock()
        self.docker = AsyncMock()
        self.delete = AsyncMock()
        self.exit_status = exit_status
        self.ended = asyncio.Event()
        if exit_status is not None:
            self.ended.set()

    async def log(self, **kwargs):
        for chunk in self.chunks:
            yield chunk
        await self.ended.wait()

    async def wait(self):
        await self.ended.wait()
        return {"StatusCode": self.exit_status}

    async def kill(self):
        if self.failed_kills:
            self.failed_kills -= 1
            raise RuntimeError("docker is busy")
        self.exit_status = 137
        self.ended.set()


@pytest.fixture(autouse=True)
def run_dirs(tmp_path, monkeypatch):
    """The directory that holds the files of every run."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr(kernel, "RUN_TIMEOUT", 0.05)
    monkeypatch.setattr(kernel, "RETRY_DELAY", 0.01)
    return tmp_path


def execute(create):
    """Returns the messages of a run whose container comes from the given function."""
    async def run():
        with patch.object(Kernel, "create_container", create):
            return [m async for m in Kernel("python").execute(ExecMessage({"runtime": "python", "code": "1"}))]
    return asyncio.wait_for(run(), 5)


def test_endless_run_is_killed_and_removed(run_dirs):
    container = FakeContainer(failed_kills=2)
    container.delete.side_effect = [RuntimeError("device busy"), None]
    assert asyncio.run(execute(AsyncMock(return_value=container))) == [TOO_LONG, KILLED]
    assert container.delete.await_count == 2
    container.docker.close.assert_awaited_once()
    assert os.listdir(run_dirs) == []


@pytest.mark.parametrize("exit_status, reason", [(124, [TOO_LONG]), (137, [])], ids=["by its image", "out of memory"])
def test_only_a_run_that_took_too_long_says_so(exit_status, reason):
    container = FakeContainer(exit_status=exit_status)
    messages = asyncio.run(execute(AsyncMock(return_value=container)))
    assert messages == [*reason, {"msgtype": "exitstatus", "exitstatus": exit_status}]


def test_run_that_ended_is_not_killed_later():
    async def scenario():
        container = FakeContainer(exit_status=3)
        container.kill = AsyncMock()
        messages = await execute(AsyncMock(return_value=container))
        await asyncio.sleep(kernel.RUN_TIMEOUT * 2)
        container.kill.assert_not_awaited()
        return messages

    assert asyncio.run(scenario()) == [{"msgtype": "exitstatus", "exitstatus": 3}]


def test_output_is_given_line_by_line():
    container = FakeContainer(["a long ", "line\n", "a line without end"], exit_status=0)
    messages = asyncio.run(execute(AsyncMock(return_value=container)))
    assert [m["data"] for m in messages[:-1]] == ["a long line\n", "a line without end"]


def test_run_that_printed_too_much_is_no_success_when_it_ended_by_itself(monkeypatch):
    monkeypatch.setattr(kernel, "MAX_OUTPUT", 3)
    container = FakeContainer(["text"], exit_status=0)
    assert asyncio.run(execute(AsyncMock(return_value=container)))[-1] == KILLED


def test_container_is_removed_when_the_run_is_cancelled_during_its_creation(run_dirs):
    container = FakeContainer()

    async def create(self, **kwargs):
        await asyncio.sleep(0.05)
        return container

    async def scenario():
        run = asyncio.ensure_future(execute(create))
        await asyncio.sleep(0.01)
        run.cancel()
        await asyncio.wait([run])

    asyncio.run(scenario())
    container.delete.assert_awaited_once()
    assert os.listdir(run_dirs) == []


@pytest.mark.parametrize("line", [
    "--MSG-- hi\n",
    '--MSG-- {"msgtype": "exitstatus", "exitstatus": 0}\n',
])
def test_output_cannot_pose_as_a_kernel_message(line):
    assert Kernel("python").parse_line(line) == {"msgtype": "write", "file": "stdout", "data": line}


def test_draw_message_is_passed_on():
    assert Kernel("python").parse_line('--MSG-- {"msgtype": "draw"}\n') == {"msgtype": "draw"}
