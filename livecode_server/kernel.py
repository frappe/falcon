"""livecode kernel to execute code in a sandbox.

Hardened variant: a request can only write its files into the per-run temp dir
(no path traversal onto the Falcon host), the program cannot write to the host
at all, and the runner container has no network, no extra capabilities, a
non-root user, a read-only rootfs and a process cap. A run that outlives RUN_TIMEOUT is killed from here.
"""
import asyncio
import aiodocker
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path
import os
import shutil
import tempfile
import json
from .msgtypes import ExecMessage
from . import config

# Megabytes a run may use, unless its runtime sets `memory`.
DEFAULT_MEMORY = 100

# Seconds a run may take, above the in-container `timeout` some runtimes have.
RUN_TIMEOUT = 15

# Options of the writable directories. What is in them counts as memory of the run.
TMPFS = 'rw,exec,nosuid,mode=1777,size=64m'

# Characters a run may print. A run that prints more is killed.
MAX_OUTPUT = 5_000_000

OUTPUT_LIMIT_MESSAGE = "\nStopped: the program printed too much.\n"

# Seconds to wait before another attempt at killing a run.
KILL_RETRY_DELAY = 1


class Busy(Exception):
    """Raised when too many runs already wait for their turn."""


class RunQueue:
    """Limits how many programs run at the same time."""
    def __init__(self):
        self.running = 0
        self.waiting = deque()

    @asynccontextmanager
    async def turn(self):
        """Waits until a program may run, or raises Busy when too many already wait."""
        max_runs = config.get_max_runs()
        if self.running < max_runs:
            self.running += 1
        elif len(self.waiting) < max_runs:
            await self.wait()
        else:
            raise Busy("too many programs are running, try again in a few seconds")
        try:
            yield
        finally:
            self.leave()

    async def wait(self):
        turn = asyncio.get_running_loop().create_future()
        self.waiting.append(turn)
        try:
            await turn
        except asyncio.CancelledError:
            if not turn.cancelled():
                # It got its turn just before it gave up.
                self.leave()
            else:
                with suppress(ValueError):
                    self.waiting.remove(turn)
            raise

    def leave(self):
        """Hands the turn to the run that waits longest."""
        while self.waiting:
            turn = self.waiting.popleft()
            if not turn.done():
                turn.set_result(None)
                return
        self.running -= 1


run_queue = RunQueue()


class Kernel:
    def __init__(self, runtime):
        self.runtime = runtime

    async def execute(self, msg: ExecMessage):
        """Executes the code and yields the messages whenever something is printed by that code.

        The caller has to hold a turn of the run queue.
        """
        kspec = config.get_runtime(self.runtime)
        code_filename = msg.code_filename or kspec['code_filename']
        run_dir = tempfile.mkdtemp()
        container = None
        try:
            if msg.code:
                self.save_file(run_dir, code_filename, msg.code)

            for f in msg.files:
                self.save_file(run_dir, f['filename'], f['contents'])

            container = await self.create_container(
                image=kspec['image'],
                command=msg.command,
                args=msg.args or kspec['command'],
                run_dir=run_dir,
                env=msg.env,
                memory=kspec.get('memory', DEFAULT_MEMORY))
            await container.start()

            # The log stream stays open until the container exits, so the
            # clock has to run beside it.
            watchdog = asyncio.create_task(self.kill_after(container, RUN_TIMEOUT))
            try:
                # TODO: read stdout and stderr seperately
                printed = 0
                async for line in self.read_docker_log_lines(container):
                    printed += len(line)
                    if printed > MAX_OUTPUT:
                        watchdog.cancel()
                        watchdog = asyncio.create_task(self.kill_after(container, 0))
                        yield dict(msgtype="write", file="stderr", data=OUTPUT_LIMIT_MESSAGE)
                        break
                    yield self.parse_line(line)
                status = await container.wait()
            finally:
                watchdog.cancel()
        finally:
            # Shielded, so that a client that disconnects cannot stop the cleanup.
            await asyncio.shield(self.clean_up(container, run_dir))
        yield {"msgtype": "exitstatus", "exitstatus": status['StatusCode']}

    async def kill_after(self, container, seconds):
        """Kills the container, trying again until it is cancelled because the run ended."""
        await asyncio.sleep(seconds)
        while True:
            try:
                return await container.kill()
            except Exception as e:
                print(f"Could not kill container {container.id}: {e}", flush=True)
                await asyncio.sleep(KILL_RETRY_DELAY)

    async def clean_up(self, container, run_dir):
        """Removes the container first, as it has the files mounted."""
        try:
            if container:
                try:
                    await container.delete(force=True)
                finally:
                    await container.docker.close()
        finally:
            shutil.rmtree(run_dir)

    def parse_line(self, line):
        """Returns the message a line of output stands for.

        The program controls its output, so a line that only looks like a
        message is treated as plain output.
        """
        if line.startswith("--MSG--"):
            try:
                msg = json.loads(line[len("--MSG--"):])
            except (ValueError, RecursionError):
                msg = None
            # only the kernel reports output and the exit status
            if isinstance(msg, dict) and msg.get("msgtype") not in (None, "write", "exitstatus"):
                return msg
        return dict(msgtype="write", file="stdout", data=line)

    async def read_docker_log_lines(self, container, max_line_length=1000000):
        """Reads the docker log line by line.

        When a line is longer, the docker api gives the line in chunks.
        This function combines the chunks into a line and returns one
        line at a time as an generator.

        Also includes a protection against very long lines. if a line
        has more than max_line_length (default 1 million), reading
        is aborted and no further data is read.
        """
        logs = container.log(stdout=True, stderr=True, follow=True)

        remaining = ""

        async for line in logs:
            line = remaining + line
            remaining = ""

            if line.endswith("\n"):
                yield line
            else:
                # protection against very large images
                # stop reading further when the line has more than max_line_length
                if len(line) > max_line_length:
                    return
                remaining = line

        if remaining:
            yield remaining

    def save_file(self, run_dir, filename, contents):
        # A request controls `filename` (files[].filename, code_filename, or a
        # multipart field name). Resolve it and refuse anything that lands
        # outside the per-run dir, so `../x` or `/etc/cron.d/x` cannot write to
        # the Falcon host.
        root = Path(run_dir).resolve()
        target = (root / filename).resolve()
        if target.parent != root:
            raise ValueError(f"invalid filename: {filename!r}")
        target.write_text(contents)
        target.chmod(0o644)

    async def create_container(self, image, command, args, run_dir, env, memory=DEFAULT_MEMORY):
        docker = aiodocker.Docker()
        print('== creating a container ==')
        # The runner must stay sealed off: no network (exercises read their
        # input from the `stdin` file, not the wire), no privilege gain, a
        # read-only rootfs, a non-root user and a process cap. It cannot write
        # to the host: /app and /tmp are in memory, and the submitted files are
        # mounted into /app one by one, read-only.
        # HOME is /tmp because Go needs a writable build cache. They need an
        # explicit `exec`, as Docker defaults to noexec and the Go runtime
        # runs its binary from there. Rust does so from /app.
        env_entries = [f'{k}={v}' for k, v in env.items()]
        options = {
            'Cmd': args,
            'Image': image,
            'User': '65534:65534',
            'Env': ["PYTHONUNBUFFERED=1", "PYTHONDONTWRITEBYTECODE=1", "HOME=/tmp"] + env_entries,
            'HostConfig': {
                'Mounts': [
                    {
                        'Type': 'bind',
                        'Source': os.path.join(run_dir, filename),
                        'Target': f'/app/{filename}',
                        'ReadOnly': True,
                    }
                    for filename in os.listdir(run_dir)
                ],
                'NetworkMode': 'none',
                'CapDrop': ['ALL'],
                'SecurityOpt': ['no-new-privileges'],
                'ReadonlyRootfs': True,
                'Tmpfs': {'/app': TMPFS, '/tmp': TMPFS},
                'PidsLimit': 256,  # a Go build alone peaks near 75
                "Memory": memory*1024*1024,
                "MemorySwap": memory*1024*1024,
                "CPUQuota": 50000,
                "CPUPeriod": 100000,
            }
        }
        if config.get_container_runtime():
            options['HostConfig']['Runtime'] = config.get_container_runtime()
        if command:
            # The images have an entrypoint, which would take the command as its arguments.
            options.update(Entrypoint=command, Cmd=[])
        return await docker.containers.create(config=options)
