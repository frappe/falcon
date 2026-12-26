"""How the kernel bounds and cleans up a run, without needing docker."""
import asyncio
import os
import shutil
import stat
import tempfile
from unittest.mock import AsyncMock, patch

import anyio
import pytest

from livecode_server import kernel
from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage


class FakeContainer:
    """Prints the given lines, then runs until it is killed."""
    def __init__(self, lines=(), start_error=None):
        self.lines = lines
        self.start = AsyncMock(side_effect=start_error)
        self.docker = AsyncMock()
        self.killed = asyncio.Event()
        self.deleted = False
        self.id = "fake"

    async def log(self, **kwargs):
        for line in self.lines:
            yield line
        await self.killed.wait()

    async def wait(self):
        await self.killed.wait()
        return {"StatusCode": 137}

    async def kill(self):
        self.killed.set()

    async def delete(self, force=False):
        await asyncio.sleep(0)
        self.deleted = True


def execute(container):
    create = patch.object(Kernel, "create_container", AsyncMock(return_value=container))
    message = ExecMessage({"runtime": "rust", "code": ""})
    return create, Kernel("rust").execute(message)


def test_endless_run_is_killed_and_removed():
    async def run():
        container = FakeContainer()
        create, messages = execute(container)
        with create, patch.object(kernel, "RUN_TIMEOUT", 0.01):
            return container, [m async for m in messages]

    container, messages = asyncio.run(asyncio.wait_for(run(), 5))
    assert messages == [{"msgtype": "exitstatus", "exitstatus": 137}]
    assert container.deleted


def test_container_is_removed_when_the_client_disconnects():
    async def run():
        container = FakeContainer(lines=["hello\n"])
        create, messages = execute(container)
        with create:
            await messages.__anext__()
            await messages.aclose()
        return container

    assert asyncio.run(asyncio.wait_for(run(), 5)).deleted


def test_container_is_removed_when_it_fails_to_start():
    async def run():
        container = FakeContainer(start_error=RuntimeError("no such command"))
        create, messages = execute(container)
        with create, pytest.raises(RuntimeError):
            await messages.__anext__()
        return container

    assert asyncio.run(asyncio.wait_for(run(), 5)).deleted


@pytest.mark.parametrize("filename", ["../x.py", "/tmp/x.py", "..", "a/b.py"])
def test_file_outside_the_run_dir_is_refused(tmp_path, filename):
    with pytest.raises(ValueError):
        Kernel("python").save_file(tmp_path, filename, "")


def test_run_that_prints_too_much_is_killed():
    async def run():
        create, messages = execute(FakeContainer(lines=["12345\n"] * 100))
        with create, patch.object(kernel, "MAX_OUTPUT", 12, create=True):
            return [m async for m in messages]

    messages = asyncio.run(asyncio.wait_for(run(), 5))
    assert [m.get("file") for m in messages] == ["stdout", "stdout", "stderr", None]
    assert messages[-1] == {"msgtype": "exitstatus", "exitstatus": 137}


def test_kill_is_tried_again_when_it_fails():
    async def run():
        container = FakeContainer()
        kill = container.kill
        attempts = []

        async def flaky_kill():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("docker is busy")
            await kill()

        container.kill = flaky_kill
        create, messages = execute(container)
        with create, patch.object(kernel, "RUN_TIMEOUT", 0.01), \
                patch.object(kernel, "KILL_RETRY_DELAY", 0.01, create=True):
            return [m async for m in messages]

    messages = asyncio.run(asyncio.wait_for(run(), 5))
    assert messages == [{"msgtype": "exitstatus", "exitstatus": 137}]


def test_files_are_removed_after_the_container_when_the_client_disconnects(tmp_path, monkeypatch):
    """A program that still runs could write more files after the removal."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    files_at_delete = []

    class WritingContainer(FakeContainer):
        async def delete(self, force=False):
            await asyncio.sleep(0.01)
            files_at_delete.extend(os.listdir(tmp_path))
            self.deleted = True

    async def run():
        container = WritingContainer(lines=["hello\n"])
        create, messages = execute(container)
        # starlette cancels a response this way when its client is gone
        with create, anyio.CancelScope() as scope:
            await messages.__anext__()
            scope.cancel()
            await messages.aclose()
        while not container.deleted or os.listdir(tmp_path):
            await asyncio.sleep(0.01)

    asyncio.run(asyncio.wait_for(run(), 5))
    assert len(files_at_delete) == 1


def test_run_dir_is_closed_to_other_host_users():
    run_dir = tempfile.mkdtemp()
    try:
        assert os.path.dirname(Kernel("python").create_root(run_dir)) == run_dir
        assert stat.S_IMODE(os.stat(run_dir).st_mode) == 0o700
    finally:
        shutil.rmtree(run_dir)


@pytest.mark.parametrize("line", [
    "--MSG-- hi\n",
    "--MSG-- [1]\n",
    pytest.param("--MSG--" + "[" * 200000, id="deeply nested"),
    '--MSG-- {"msgtype": "write"}\n',
    '--MSG-- {"msgtype": "exitstatus", "exitstatus": 0}\n',
])
def test_output_cannot_pose_as_a_kernel_message(line):
    assert Kernel("python").parse_line(line) == {"msgtype": "write", "file": "stdout", "data": line}


def test_draw_message_is_passed_on():
    assert Kernel("python").parse_line('--MSG-- {"msgtype": "draw"}\n') == {"msgtype": "draw"}
