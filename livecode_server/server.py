"""livecode server.
"""
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.endpoints import WebSocketEndpoint
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.responses import StreamingResponse, PlainTextResponse
from starlette.routing import Route, WebSocketRoute, Mount
from starlette.templating import Jinja2Templates
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocketDisconnect
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
import asyncio
import hmac
import json
import jwt
import time
import shlex
from contextlib import aclosing, suppress
from .kernel import Busy, Kernel, run_queue
from .utils import templates_dir, static_dir, codemirror_dir
from .msgtypes import ExecMessage, InvalidMessage
from .origin import is_allowed_origin
from . import config

# Bytes of a request. It is read into memory before the run gets its turn.
MAX_REQUEST = 10_000_000

templates = Jinja2Templates(directory=templates_dir)

async def home(request):
    return templates.TemplateResponse(request, 'index.html')

async def run_while_connected(run, receive):
    """Returns what the run returns, and stops it when the client leaves before that."""
    run = asyncio.create_task(run)
    gone = asyncio.create_task(wait_for_disconnect(receive))
    try:
        await asyncio.wait([run, gone], return_when=asyncio.FIRST_COMPLETED)
        if not run.done():
            raise ClientDisconnect
        return run.result()
    finally:
        run.cancel()
        gone.cancel()
        await asyncio.wait([run, gone])

async def wait_for_disconnect(receive):
    """Messages that arrive during a run are ignored."""
    while (await receive())["type"] not in ("websocket.disconnect", "http.disconnect"):
        pass

class LiveCode(WebSocketEndpoint):
    """The websocket endpoint for livecode.
    """
    encoding = 'json'

    async def dispatch(self):
        # A client that leaves during a run is no error.
        with suppress(ClientDisconnect, WebSocketDisconnect):
            await super().dispatch()

    async def on_connect(self, ws):
        origin = ws.headers.get("origin", "")
        print(f"Incoming origin: {origin}", flush=True)
        # With an API key, the token of each run decides instead.
        if config.get_api_key() or await is_allowed_origin(origin):
            await ws.accept()
            await ws.send_json({"msgtype": "welcome", "message": "welcome to livecode"})
        else:
            await ws.close()

    async def on_receive(self, ws, msg):
        """This function is called whenever a message is received from the client.
        """
        msgtype = msg.get("msgtype") if isinstance(msg, dict) else None
        if msgtype == "ping":
            await self.on_ping(ws, msg)
        elif msgtype == "quit":
            await self.on_quit(ws, msg)
        elif msgtype == "exec":
            try:
                check_token(msg.get("token"))
                await self.on_exec(ws, ExecMessage(msg))
            except (InvalidMessage, Busy) as e:
                await ws.send_json({"msgtype": "error", "error": str(e)})
                await ws.close()
        else:
            await self.on_unknown_message(ws, msg)

    async def on_ping(self, ws, msg):
        await ws.send_json({"msgtype": "pong"})

    async def on_quit(self, ws, msg):
        await ws.send_json({"msgtype": "goodbye"})
        await ws.close()

    async def on_exec(self, ws, msg: ExecMessage):
        """Runs the code, and stops it as soon as the client is gone."""
        await run_while_connected(self.send_output(ws, msg), ws.receive)
        await ws.close()

    async def send_output(self, ws, msg):
        async with run_queue.turn(), aclosing(Kernel(msg.runtime).execute(msg)) as messages:
            async for kmsg in messages:
                await ws.send_json(kmsg)

    async def on_unknown_message(self, ws, msg):
        msgtype = msg.get("msgtype") if isinstance(msg, dict) else None
        await ws.send_json({
            "msgtype": "error",
            "error": f"Unknown message type: {msgtype}",
            "msg": msg
        })


def check_token(token):
    """Refuses a session to run code without a token that is signed with the API key.

    A web page cannot keep the key itself, so its server gives it a token that expires soon.
    """
    api_key = config.get_api_key()
    if not api_key:
        return
    try:
        jwt.decode(token, api_key, algorithms=["HS256"], options={"require": ["exp"]})
    except (jwt.InvalidTokenError, ValueError):
        raise InvalidMessage("a valid token is required") from None

async def check_access(request):
    """Refuses a request to run code that comes from an unknown caller.

    A browser always names the page a POST comes from, so other websites are
    refused even without a key. Other programs can claim any origin, so only
    the key keeps those out.
    """
    api_key = config.get_api_key()
    if api_key:
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {api_key}".encode()):
            raise HTTPException(401, "a valid API key is required")
        return
    origin = request.headers.get("origin")
    if origin is not None and not await is_allowed_origin(origin):
        raise HTTPException(403, "this website may not run code")

def _get_runtime_env(request):
    if 'x-falcon-env' in request.headers:
        value = request.headers['x-falcon-env']
        try:
            env = dict(kv.split("=", 1) for kv in value.split())
        except ValueError:
            raise InvalidMessage("X-Falcon-Env must hold NAME=value pairs") from None
    else:
        env = {}
    if "x-falcon-mode" in request.headers:
        env['FALCON_MODE'] = request.headers['x-falcon-mode']
    return env

def _decode(contents):
    try:
        return contents.decode("utf-8")
    except UnicodeDecodeError:
        raise InvalidMessage("code must be valid utf-8") from None

def _get_runtime_args(request):
    args = request.headers.get("X-falcon-args")
    if args:
        try:
            return shlex.split(args)
        except ValueError as e:
            raise InvalidMessage(f"X-Falcon-Args can not be read: {e}") from None
    else:
        return []

async def runtime_exec(request):
    await check_access(request)
    t0 = time.time()
    runtime = request.path_params['runtime']
    env = _get_runtime_env(request)
    args = _get_runtime_args(request)

    if not config.has_runtime(runtime):
        return PlainTextResponse(status_code=404)

    if "multipart/form-data" in request.headers.get('content-type', ''):
        form = await request.form()
        exec_msg = ExecMessage({
            "runtime": runtime,
            "env": env,
            "code": "",
            "files": [
                {"filename": name, "contents": _decode(await f.read())}
                for name, f in form.items()
                if isinstance(f, UploadFile)],
            "args": args
        })
    else:
        code_bytes = await request.body()
        code = _decode(code_bytes)
        exec_msg = ExecMessage({
            "runtime": runtime,
            "code": code,
            "env": env,
            "args": args
        })

    k = Kernel(runtime)
    async def process():
        output = []
        exit_status = -1
        async with run_queue.turn(), aclosing(k.execute(exec_msg)) as messages:
            async for msg in messages:
                if msg['msgtype'] == 'write':
                    output.append(msg['data'])
                elif msg['msgtype'] == 'exitstatus':
                    exit_status = msg['exitstatus']
        return exit_status, "".join(output)

    try:
        exit_status, output = await run_while_connected(process(), request.receive)
    except TimeoutError:
        raise HTTPException(504, "the program could not be started and finished in time") from None
    t1 = time.time()
    dt = t1-t0
    headers = {
        "X-Falcon-Exit-Status": str(exit_status),
        "X-Falcon-Time-Taken": str(dt)
    }
    return PlainTextResponse(output, media_type="text/plain", headers=headers)

class RunResponse(StreamingResponse):
    """Ends the run together with the response, also when the client left.

    It waits for its turn first, as the status can not change once the response started.
    """
    async def __call__(self, scope, receive, send):
        with suppress(ClientDisconnect):
            await run_while_connected(self.run(send), receive)

    async def run(self, send):
        # Not super().__call__, which stops the run again and again and so cuts off its cleanup.
        async with run_queue.turn(), aclosing(self.body_iterator):
            await self.stream_response(send)

async def livecode_exec(request):
    """Simple API endpoint to execute code and get all the output in the response.
    """
    await check_access(request)
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        raise InvalidMessage("the body must be JSON") from None
    exec_msg = ExecMessage(data)
    k = Kernel(exec_msg.runtime)

    # When raw_output is set, the JSON is sent directly without filtering
    raw = data.get("raw_output")

    async def process():
        async with aclosing(k.execute(exec_msg)) as messages:
            async for msg in messages:
                if raw:
                    yield json.dumps(msg) + "\n"
                else:
                    if msg['msgtype'] == 'write':
                        yield msg['data']

    return RunResponse(process(), media_type='text/plain')

async def invalid_message(request, exc):
    return PlainTextResponse(str(exc), status_code=400)

async def busy(request, exc):
    return PlainTextResponse(str(exc), status_code=503, headers={"Retry-After": "5"})

async def client_left(request, exc):
    """Ends the request without an error in the log. Nobody gets this answer."""
    return PlainTextResponse(status_code=499)

middleware = [
    Middleware(CORSMiddleware,
        allow_origins=['*'],
        allow_methods=['GET', 'POST'],
        allow_headers=['x-falcon-mode', 'x-falcon-env', 'x-falcon-args'])
]
app = Starlette(
    routes=[
        Route('/', home),
        Route('/exec', livecode_exec, methods=['POST'], max_body_size=MAX_REQUEST),
        Route('/runtimes/{runtime}', runtime_exec, methods=['POST'], max_body_size=MAX_REQUEST),
        WebSocketRoute("/livecode", LiveCode),
        Mount('/static/codemirror', app=StaticFiles(directory=codemirror_dir), name="codemirror"),
        Mount('/static', app=StaticFiles(directory=static_dir), name="static"),
    ],
    middleware=middleware,
    exception_handlers={InvalidMessage: invalid_message, ClientDisconnect: client_left, Busy: busy})
