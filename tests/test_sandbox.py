"""What a submission can do from inside a real container."""
import json
from unittest.mock import patch

from aiodocker.images import DockerImages
from starlette.testclient import TestClient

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
