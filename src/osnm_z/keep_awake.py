"""Ask the operating system not to sleep on its own during a mint."""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from . import logging

_ES_CONTINUOUS = 0x8000_0000
_ES_SYSTEM_REQUIRED = 0x0000_0001


@asynccontextmanager
async def keep_awake() -> AsyncIterator[None]:
    """Hold off idle sleep until exit; closing a laptop lid can still put the computer to sleep."""
    if sys.platform == "win32":
        # Windows ties the request to the calling thread, so the same thread must clear it.
        set_state = ctypes.windll.kernel32.SetThreadExecutionState
        set_state.argtypes = [ctypes.c_uint32]
        set_state.restype = ctypes.c_uint32
        if not set_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
            _warn_sleep_possible()
        try:
            yield
        finally:
            set_state(_ES_CONTINUOUS)
    else:
        try:
            process = await _start_helper()
        except OSError:
            _warn_sleep_possible()
            yield
            return
        watcher = asyncio.create_task(_warn_when_helper_ends(process))
        try:
            yield
        finally:
            watcher.cancel()
            assert process.stdin is not None
            process.stdin.close()
            with suppress(ProcessLookupError):
                process.terminate()
            await process.wait()


async def _start_helper() -> asyncio.subprocess.Process:
    """Start the system's own tool, which also ends by itself if this process is killed."""
    if sys.platform == "darwin":
        command = ["caffeinate", "-i", "-w", str(os.getpid())]
    else:
        # `cat` runs until the pipe from this process closes.
        command = ["systemd-inhibit", "--what=idle:sleep", "--who=osnm-z", "--why=NFT mint", "cat"]
    return await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        # Outside the terminal's process group, Ctrl+C reaches only this process.
        start_new_session=True,
    )


async def _warn_when_helper_ends(process: asyncio.subprocess.Process) -> None:
    await process.wait()
    _warn_sleep_possible()


def _warn_sleep_possible() -> None:
    logging.warn("The computer may sleep during the countdown; turn off sleep until the mint ends.")
