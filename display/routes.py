"""``/app/v1/display`` routes: list the host's screens and windows, stream one of them, relay input.

One viewer at a time: a new stream replaces the previous one. Off unless ``HERMES_APP_DISPLAY=1``.
"""
import asyncio
import json
import logging
import re

from aiohttp import WSMsgType, web

from . import runner

logger = logging.getLogger(__name__)

TARGET = re.compile(r"^(display:\d+|window:\d+|app:[A-Za-z0-9._-]+)$", re.ASCII)
MAX_RECORD = 32 * 1024 * 1024
WARM_KEY = web.AppKey("hermes_app_display_warm", asyncio.Task)


class _Session:
    """One open stream: the helper process and the socket, torn down together."""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self.proc = None
        self.tasks: list[asyncio.Task] = []
        self._closing = False
        self._closed: asyncio.Future | None = None

    async def run(self, target: str, max_px: int) -> None:
        try:
            proc = await runner.start(target, max_px)
        except runner.DisplayError as exc:
            await self.ws.send_str(json.dumps({"type": "error", "message": str(exc)}))
            return
        if self._closing:
            proc.kill()
            await proc.wait()
            return
        self.proc = proc
        self.tasks = [asyncio.create_task(self._pump_out()), asyncio.create_task(self._pump_in())]
        await asyncio.wait(self.tasks, return_when=asyncio.FIRST_COMPLETED)

    async def _pump_out(self) -> None:
        """Helper records to the app: J as binary, S as text."""
        try:
            stdout = self.proc.stdout
            while True:
                header = await stdout.readexactly(5)
                length = int.from_bytes(header[1:5], "big")
                if length > MAX_RECORD:
                    raise ValueError("record too large")
                payload = await stdout.readexactly(length)
                if header[0:1] == b"J":
                    await self.ws.send_bytes(payload)
                elif header[0:1] == b"S":
                    await self.ws.send_str(payload.decode("utf-8", errors="replace"))
        except Exception:
            logger.debug("hermes_app: display helper output ended", exc_info=True)

    async def _pump_in(self) -> None:
        """App messages to the helper: one JSON object per line, anything else dropped."""
        try:
            async for msg in self.ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    obj = json.loads(msg.data)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                self.proc.stdin.write(json.dumps(obj).encode("utf-8") + b"\n")
                await self.proc.stdin.drain()
        except Exception:
            logger.debug("hermes_app: display input ended", exc_info=True)

    async def replace(self) -> None:
        try:
            await self.ws.send_str(json.dumps({"type": "error", "message": "Opened on another device"}))
        except Exception:
            pass
        await self.close()

    async def close(self) -> None:
        if self._closed is None:
            self._closed = asyncio.ensure_future(self._shutdown())
        await asyncio.shield(self._closed)

    async def _shutdown(self) -> None:
        self._closing = True
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            except Exception:
                logger.debug("hermes_app: display helper stop failed", exc_info=True)
        if not self.ws.closed:
            await self.ws.close()
        global _current
        if _current is self:
            _current = None


_current: _Session | None = None  # the one open viewer


def _disabled() -> web.Response:
    return web.json_response({"error": "display disabled"}, status=404)


def _int_or_none(text: str):
    try:
        return int(text)
    except ValueError:
        return None


def wire(app: web.Application, authed, prefix: str) -> None:
    base = prefix + "/display"

    async def targets(request: web.Request) -> web.Response:
        if not runner.enabled():
            return _disabled()
        try:
            data = await runner.targets()
        except runner.DisplayError as exc:
            return web.json_response({"error": str(exc)}, status=503)
        return web.json_response(data)

    async def stream(request: web.Request) -> web.StreamResponse:
        global _current
        if not runner.enabled():
            return _disabled()
        target = request.query.get("target", "")
        if not TARGET.fullmatch(target):
            return web.json_response({"error": "bad target"}, status=400)
        max_px = _int_or_none(request.query.get("max", "1920"))
        if max_px is None:
            return web.json_response({"error": "bad max"}, status=400)
        max_px = min(3840, max(640, max_px))

        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=65536)
        await ws.prepare(request)
        session = _Session(ws)
        previous, _current = _current, session
        if previous is not None:
            await previous.replace()
        try:
            await session.run(target, max_px)
        finally:
            await session.close()
        return ws

    async def warm() -> None:
        try:
            await runner.ensure_built()
        except Exception as exc:
            logger.warning("hermes_app: display helper not built: %s", exc)

    async def on_startup(app: web.Application) -> None:
        if runner.enabled():
            app[WARM_KEY] = asyncio.create_task(warm())

    async def on_cleanup(app: web.Application) -> None:
        task = app.get(WARM_KEY)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if _current is not None:
            await _current.close()

    app.router.add_route("GET", base + "/targets", authed(targets))
    app.router.add_route("GET", base + "/stream", authed(stream))
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
