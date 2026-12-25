"""``/app/v1/vault`` routes: Bitwarden connection, sync, pause and prompt answers. No route returns a secret."""
import asyncio
import json
import logging

from aiohttp import web

from . import prompts, vault

log = logging.getLogger(__name__)

MAX_BODY = 8192


async def _body(request: web.Request):
    """The JSON object of a small request, else None. Never logged."""
    if request.content_length is None or request.content_length > MAX_BODY:
        return None
    try:
        data = json.loads(await request.read())
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _bad(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


async def _status() -> web.Response:
    return web.json_response(await asyncio.get_running_loop().run_in_executor(None, vault.status))


def wire(app: web.Application, authed, prefix: str) -> None:
    base = prefix + "/vault"

    async def get_vault(request: web.Request) -> web.Response:
        return await _status()

    async def put_bitwarden(request: web.Request) -> web.Response:
        data = await _body(request)
        if data is None:
            return _bad("bad body")
        args = (data.get("server"), data.get("client_id"), data.get("client_secret"), data.get("password"))
        try:
            await asyncio.get_running_loop().run_in_executor(None, vault.connect, *args)
        except (ValueError, vault.VaultError) as exc:
            return _bad(str(exc))
        except Exception:
            log.exception("hermes_app: vault connect failed")
            return _bad("connect failed")
        return await _status()

    async def delete_bitwarden(request: web.Request) -> web.Response:
        await asyncio.get_running_loop().run_in_executor(None, vault.disconnect)
        return await _status()

    async def post_sync(request: web.Request) -> web.Response:
        await asyncio.get_running_loop().run_in_executor(None, vault.sync)
        return await _status()

    async def put_paused(request: web.Request) -> web.Response:
        data = await _body(request)
        if data is None or not isinstance(data.get("paused"), bool):
            return _bad("bad body")
        await asyncio.get_running_loop().run_in_executor(None, vault.set_paused, data["paused"])
        return await _status()

    async def post_prompt(request: web.Request) -> web.Response:
        data = await _body(request)
        if data is None:
            return _bad("bad body")
        try:
            found = prompts.answer(request.match_info["id"], data)
        except ValueError as exc:
            return _bad(str(exc))
        if not found:
            return _bad("gone", 404)
        return web.json_response({"ok": True})

    for method, path, handler in (
        ("GET", "", get_vault),
        ("PUT", "/bitwarden", put_bitwarden),
        ("DELETE", "/bitwarden", delete_bitwarden),
        ("POST", "/sync", post_sync),
        ("PUT", "/paused", put_paused),
        ("POST", "/prompts/{id}", post_prompt),
    ):
        app.router.add_route(method, base + path, authed(handler))
