"""How much memory the container of a run is started with."""
import asyncio
from unittest.mock import AsyncMock, patch

from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage


class FinishedContainer:
    """A container that printed nothing and exited."""
    start = AsyncMock()
    docker = AsyncMock()

    def log(self, **kwargs):
        async def lines():
            return
            yield
        return lines()

    async def wait(self):
        return {"StatusCode": 0}

    async def delete(self, force=False):
        pass


def memory_for(runtime):
    async def run():
        create = AsyncMock(return_value=FinishedContainer())
        with patch.object(Kernel, "create_container", create):
            async for _ in Kernel(runtime).execute(ExecMessage({"runtime": runtime, "code": ""})):
                pass
        return create.call_args.kwargs["memory"]

    return asyncio.run(run())


def test_a_run_gets_100_mb():
    assert memory_for("python") == 100


def test_javascript_gets_room_for_node():
    assert memory_for("javascript") == 256


def test_rust_gets_room_for_its_compiler():
    assert memory_for("rust") == 256
