"""livecode kernel to execute code in a sandbox.
"""
import asyncio
import aiodocker
from contextlib import asynccontextmanager
from pathlib import Path
import os
import tempfile
import time
import json
from .msgtypes import ExecMessage
from . import config

# Megabytes a run may use, unless its runtime sets `memory`.
DEFAULT_MEMORY = 100

# Seconds a program may run.
RUN_TIMEOUT = 15

# Seconds a run may take in all, with starting its container and sending its output.
TURN_TIMEOUT = 30

# Runs that may wait for each one that runs. LMS sends up to 5 at once for a submission.
WAITING_PER_RUN = 5

# The status of a program that was killed.
KILLED = 137

# The status of `timeout`, which some images use to stop a program before RUN_TIMEOUT.
TIMED_OUT = 124

# Seconds a run may wait for its turn. LMS gives up on an answer after 20.
WAIT_TIMEOUT = 10

# Seconds to wait before another attempt at killing or removing a container.
RETRY_DELAY = 1

# The result of a run is worth more than its container, so this ends at some point.
DELETE_ATTEMPTS = 5

# Characters a program may print before it is killed.
MAX_OUTPUT = 5_000_000

# Lines too, as docker needs 80 bytes or more for each and drops the oldest once its log is full.
MAX_LINES = 100_000

# Docker writes the output to the server's disk, also what Falcon has not read yet.
LOG_CONFIG = {'Type': 'json-file', 'Config': {'max-size': '50m', 'max-file': '2'}}

# The writable directories of a run are in memory and count as memory it uses. Docker
# defaults to noexec, but Go and Rust run what they compile from there.
TMPFS = 'rw,exec,nosuid,mode=1777,size=64m'

# The submission is copied, so that a program can change its files but not the server's.
# Its own timeout ends the program when Falcon itself is gone and can not kill it.
START_COMMAND = ['sh', '-c', f'cp -r /submission/. /app/ && exec timeout -s KILL {RUN_TIMEOUT + 5} "$@"', 'sh']

class TooMuchOutput(Exception):
    """Raised when a program printed more than MAX_OUTPUT or MAX_LINES."""


class Busy(Exception):
    """Raised when a run can not get its turn soon."""
    def __str__(self):
        return "too many programs are running, try again in a few seconds"


class RunQueue:
    """Limits how many programs run at the same time."""
    def __init__(self):
        self.max_runs = config.get_max_runs()
        self.free = asyncio.Semaphore(self.max_runs)
        self.waiting = 0

    @asynccontextmanager
    async def turn(self):
        """Waits until a program may run, or raises Busy when that takes too long."""
        if self.free.locked() and self.waiting >= WAITING_PER_RUN * self.max_runs:
            raise Busy
        self.waiting += 1
        try:
            async with asyncio.timeout(WAIT_TIMEOUT):
                await self.free.acquire()
        except TimeoutError:
            raise Busy from None
        finally:
            self.waiting -= 1
        try:
            # A client that does not read its output would keep the turn forever.
            async with asyncio.timeout(TURN_TIMEOUT):
                yield
        finally:
            self.free.release()


run_queue = RunQueue()


class Kernel:
    def __init__(self, runtime):
        self.runtime = runtime

    async def execute(self, msg: ExecMessage):
        """Executes the code and yields the messages whenever something is printed by that code.

        The caller has to hold a turn of the run queue.
        """
        async with self.new_container(msg) as container:
            await container.start()
            # The log stays open until the program ends, so the clock runs beside it.
            watchdog = asyncio.create_task(self.kill_after(container, RUN_TIMEOUT))
            end = time.monotonic() + RUN_TIMEOUT
            try:
                try:
                    # TODO: read stdout and stderr seperately
                    async for line in self.read_docker_log_lines(container):
                        yield self.parse_line(line)
                    status = (await container.wait())['StatusCode']
                    if status == TIMED_OUT or (status == KILLED and time.monotonic() >= end):
                        yield dict(msgtype="write", file="stderr", data="\nStopped: the program ran too long.\n")
                except TooMuchOutput:
                    # Removing the container kills the program, if it did not end by itself.
                    status = KILLED
                    yield dict(msgtype="write", file="stderr", data="\nStopped: the program printed too much.\n")
            finally:
                watchdog.cancel()
        yield {"msgtype": "exitstatus", "exitstatus": status}

    @asynccontextmanager
    async def new_container(self, msg):
        """Gives a container for the message, and removes it and its files afterwards."""
        kspec = config.get_runtime(self.runtime)
        with tempfile.TemporaryDirectory() as root:
            os.chmod(root, 0o755)  # the program runs as another user
            if msg.code:
                self.save_file(root, msg.code_filename or kspec['code_filename'], msg.code)

            for f in msg.files:
                self.save_file(root, f['filename'], f['contents'])

            # Shielded, as a creation that is cut off can leave a container nobody knows of.
            creation = asyncio.create_task(self.create_container(
                image=kspec['image'],
                command=msg.command,
                args=msg.args or kspec.get('command'),
                root=root,
                env=msg.env,
                memory=kspec.get('memory', DEFAULT_MEMORY)))
            try:
                yield await asyncio.shield(creation)
            finally:
                await asyncio.shield(self.remove_container(creation))

    async def remove_container(self, creation):
        await asyncio.wait([creation])
        if creation.exception():
            return
        container = creation.result()
        try:
            for _ in range(DELETE_ATTEMPTS):
                try:
                    return await container.delete(force=True)
                except Exception as e:
                    print(f"Could not remove container {container.id}: {e}", flush=True)
                    await asyncio.sleep(RETRY_DELAY)
        finally:
            await container.docker.close()

    async def kill_after(self, container, seconds):
        """Kills the container, trying again until it is cancelled because the run ended."""
        await asyncio.sleep(seconds)
        while True:
            try:
                return await container.kill()
            except Exception as e:
                print(f"Could not kill container {container.id}: {e}", flush=True)
                await asyncio.sleep(RETRY_DELAY)

    def parse_line(self, line):
        """Returns the message a line of output stands for, such as one to draw something.

        Only the kernel reports output and the exit status, so a line that
        claims to do that is plain output, like one that can not be read.
        """
        if line.startswith("--MSG--"):
            try:
                msg = json.loads(line[len("--MSG--"):])
            except (ValueError, RecursionError):
                msg = None
            if isinstance(msg, dict) and msg.get("msgtype") not in (None, "write", "exitstatus"):
                return msg
        return dict(msgtype="write", file="stdout", data=line)

    async def read_docker_log_lines(self, container):
        """Reads the docker log line by line, up to MAX_OUTPUT and MAX_LINES.

        When a line is longer, the docker api gives the line in chunks.
        This function combines the chunks into a line and returns one
        line at a time as an generator.
        """
        printed = lines = 0
        line = ""
        async for chunk in container.log(stdout=True, stderr=True, follow=True):
            printed += len(chunk)
            lines += 1
            if printed > MAX_OUTPUT or lines > MAX_LINES:
                raise TooMuchOutput
            line += chunk
            if line.endswith("\n"):
                yield line
                line = ""

        if line:
            yield line

    def save_file(self, root, filename, contents):
        path = Path(root, filename)
        path.write_text(contents)
        path.chmod(0o644)

    async def create_container(self, image, command, args, root, env, memory=DEFAULT_MEMORY):
        print('== creating a container ==')
        env_entries = [f'{k}={v}' for k, v in env.items()]
        options = {
            'Entrypoint': START_COMMAND,
            'Image': image,
            'User': '65534:65534',
            # Go keeps its build cache in HOME
            'Env': ["PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1", "HOME=/tmp"] + env_entries,
            'HostConfig': {
                'Binds': [
                    root + ":/submission:ro"
                ],
                'Tmpfs': {'/app': TMPFS, '/tmp': TMPFS},
                'Init': True,  # the timeout of Alpine can not kill the first process of a container
                'ReadonlyRootfs': True,
                'NetworkMode': 'none',
                'CapDrop': ['ALL'],
                'SecurityOpt': ['no-new-privileges'],
                'PidsLimit': 256,  # a Go build alone peaks near 75
                "Memory": memory*1024*1024,
                "MemorySwap": memory*1024*1024,
                "CPUQuota": 50000,
                "CPUPeriod": 100000,
                'LogConfig': LOG_CONFIG,
                'Runtime': config.get_container_runtime(),
            }
        }
        docker = aiodocker.Docker()
        try:
            image_config = (await docker.images.inspect(image))['Config']
            options['Cmd'] = command or (image_config.get('Entrypoint') or []) + (args or image_config.get('Cmd') or [])
            return await docker.containers.create(config=options)
        except BaseException:
            await docker.close()
            raise
