"""What a submission can do from inside a real container."""
import asyncio
import json
from unittest.mock import patch

import pytest
from aiodocker.exceptions import DockerError
from aiodocker.images import DockerImages
from starlette.testclient import TestClient

from livecode_server import config, kernel
from livecode_server.kernel import Kernel
from livecode_server.msgtypes import ExecMessage
from livecode_server.server import app


def run_python(code, **data):
    """Returns the output and the exit status of the code."""
    response = TestClient(app).post("/exec", json={"runtime": "python", "code": code, "raw_output": True, **data})
    messages = [json.loads(line) for line in response.text.splitlines()]
    output = "".join(m["data"] for m in messages if m["msgtype"] == "write")
    return output, messages[-1]["exitstatus"]


def test_run_has_no_network_and_no_privileges():
    output, _ = run_python("""
import os
status = dict(line.split(":", 1) for line in open("/proc/self/status"))
print(os.getuid(), os.listdir("/sys/class/net"))
print("capabilities", int(status["CapBnd"], 16), "no new privileges", int(status["NoNewPrivs"]))
print("read-only", os.statvfs("/").f_flag & os.ST_RDONLY)
""")
    assert output == "65534 ['lo']\ncapabilities 0 no new privileges 1\nread-only 1\n"


def test_image_without_an_entrypoint_runs_its_default_command():
    async def inspect(self, name):
        return {"Config": {"Entrypoint": None, "Cmd": ["python", "main.py"]}}

    with patch.object(DockerImages, "inspect", inspect):
        assert run_python("print('hi')") == ("hi\n", 0)


def test_run_is_limited_in_processes_memory_and_cpu():
    """Reads the limits the kernel enforces, on a host with cgroup v2."""
    output, _ = run_python("""
for name in ["pids.max", "memory.max", "memory.swap.max", "cpu.max"]:
    print(name, open("/sys/fs/cgroup/" + name).read(), end="")
""")
    assert output == f"pids.max 256\nmemory.max {100 * 2**20}\nmemory.swap.max 0\ncpu.max 50000 100000\n"


def test_run_can_change_its_files_but_not_those_on_the_server():
    output, _ = run_python("""
import os
open("notes.txt", "a").write(" and more")
print(open("notes.txt").read())
print(os.access("/submission", os.W_OK), os.statvfs("/submission").f_flag & os.ST_RDONLY)
print([m.split()[2] for m in open("/proc/mounts") if m.split()[1] == "/app"])
""", files=[{"filename": "notes.txt", "contents": "text"}])
    assert output == "text and more\nFalse 1\n['tmpfs']\n"


@pytest.mark.parametrize("code", ["while True: os.write(1, bytes(2**20))", "while True: os.write(1, b'x\\n' * 2**10)"],
                         ids=["one line", "short lines"])
def test_run_that_prints_without_end_is_killed(monkeypatch, code):
    monkeypatch.setattr(kernel, "MAX_LINES", 5000)
    output, exit_status = run_python(f"import os\n{code}")
    assert "printed too much" in output
    assert exit_status == 137


@pytest.mark.parametrize("runtime", ["python", "rust"])  # Debian and Alpine
def test_program_ends_without_falcon(runtime):
    """The container is started and then left alone, as when Falcon is killed."""
    async def scenario():
        message = ExecMessage({"runtime": runtime, "command": ["sleep", "60"]})
        async with Kernel(runtime).new_container(message) as container:
            await container.start()
            return await container.wait(timeout=10)

    command = [part.replace(f"KILL {kernel.RUN_TIMEOUT + 5} ", "KILL 1 ") for part in kernel.START_COMMAND]
    with patch.object(kernel, "START_COMMAND", command):
        assert asyncio.run(scenario())["StatusCode"] in (124, 137)  # depends on the version of timeout


def test_output_on_the_disk_of_the_server_is_limited():
    async def get_log_config():
        async with Kernel("python").new_container(ExecMessage({"runtime": "python"})) as container:
            return (await container.show())["HostConfig"]["LogConfig"]

    assert asyncio.run(get_log_config()) == kernel.LOG_CONFIG


def test_run_uses_the_configured_container_runtime():
    with patch.dict(config.CONFIG, container_runtime="no-such-runtime"), \
            pytest.raises(DockerError, match="no-such-runtime"):
        run_python("print(1)")
