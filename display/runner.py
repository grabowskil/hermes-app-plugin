"""Build and run the host display helper (``helper/main.swift``).

The helper is compiled on the host with ``swiftc`` on first use and cached under the plugin's data
folder, named by a hash of its source, so a plugin update that changes the source builds again.
Everything here runs the helper as a child process; no shell is involved.
"""
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from .. import store

logger = logging.getLogger(__name__)

ENV = "HERMES_APP_DISPLAY"
SOURCE = Path(__file__).resolve().parent / "helper" / "main.swift"
BUILD_TIMEOUT = 180
LIST_TIMEOUT = 15
TAIL = 600  # characters of compiler or helper stderr shown in errors
_build_lock = asyncio.Lock()


class DisplayError(Exception):
    """The helper is missing, failed or timed out. The message is safe to show the app."""


def enabled() -> bool:
    return sys.platform == "darwin" and os.environ.get(ENV, "").strip().lower() in ("1", "true", "yes")


def _digest() -> str | None:
    try:
        return hashlib.sha256(SOURCE.read_bytes()).hexdigest()[:12]
    except OSError:
        return None


def binary_path() -> Path | None:
    """Where the built helper lives for the current source; None when the source is missing."""
    digest = _digest()
    if digest is None:
        return None
    return store.DATA_DIR / "display" / f"hermes-display-{digest}"


def available() -> bool:
    if not enabled():
        return False
    path = binary_path()
    return path is not None and (path.exists() or shutil.which("swiftc") is not None)


def _tail(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").strip()[-TAIL:]


async def ensure_built() -> Path:
    async with _build_lock:
        path = binary_path()
        if path is None:
            raise DisplayError("display helper source is missing")
        if path.exists():
            return path
        if shutil.which("swiftc") is None:
            raise DisplayError("swiftc not found; install the Xcode Command Line Tools")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".building-{path.name}-{os.getpid()}"
        proc = await asyncio.create_subprocess_exec(
            "swiftc", "-O", str(SOURCE), "-o", str(tmp),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), BUILD_TIMEOUT)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            tmp.unlink(missing_ok=True)
            raise DisplayError("display helper build timed out")
        if proc.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise DisplayError("display helper build failed: " + _tail(err))
        os.chmod(tmp, 0o700)
        os.replace(tmp, path)
        for old in path.parent.glob("hermes-display-*"):
            if old != path:
                old.unlink(missing_ok=True)
        return path


async def targets() -> dict:
    binary = await ensure_built()
    proc = await asyncio.create_subprocess_exec(
        str(binary), "list", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), LIST_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise DisplayError("listing the screen timed out")
    if proc.returncode != 0:
        raise DisplayError("listing the screen failed: " + (_tail(err) or f"exit {proc.returncode}"))
    try:
        data = json.loads(out)
    except ValueError:
        raise DisplayError("the display helper returned bad JSON")
    if not isinstance(data, dict):
        raise DisplayError("the display helper returned bad JSON")
    return data


async def start(target: str, max_px: int) -> asyncio.subprocess.Process:
    binary = await ensure_built()
    try:
        return await asyncio.create_subprocess_exec(
            str(binary), "stream", "--target", target, "--max", str(max_px),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        raise DisplayError(f"could not start the display helper: {exc}")
