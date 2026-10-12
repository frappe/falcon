"""What a run may write to, and how long it may take."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from livecode_server import kernel
from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage


class EndlessContainer:
    """A container that keeps its log open until it is killed."""
    def __init__(self):
        self.killed = asyncio.Event()

    def log(self, **kwargs):
        async def lines():
            await self.killed.wait()
            return
            yield
        return lines()

    async def wait(self):
        await self.killed.wait()
        return {"StatusCode": 137}

    async def kill(self):
        self.killed.set()

    async def delete(self, force=False):
        pass


def test_an_endless_run_is_killed():
    async def run():
        start = AsyncMock(return_value=EndlessContainer())
        with patch.object(Kernel, "start_container", start), patch.object(kernel, "RUN_TIMEOUT", 0.01):
            return [m async for m in Kernel("rust").execute(ExecMessage({"runtime": "rust", "code": ""}))]

    messages = asyncio.run(asyncio.wait_for(run(), 5))
    assert messages == [{"msgtype": "exitstatus", "exitstatus": 137}]


@pytest.mark.parametrize("filename", ["../escape.py", "/tmp/escape.py", "..", "a/b.py"])
def test_a_file_outside_the_run_directory_is_refused(tmp_path, filename):
    with pytest.raises(ValueError):
        Kernel("python").save_file(tmp_path, filename, "")
