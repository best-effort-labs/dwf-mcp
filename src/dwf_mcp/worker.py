"""Cooperative cancellation for blocking acquisition loops."""
from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import ParamSpec, TypeVar

from anyio import CancelScope

_P = ParamSpec("_P")
_T = TypeVar("_T")
_active: ContextVar[tuple[threading.Lock, threading.Event] | None] = ContextVar(
    "acquisition", default=None
)


def wait_for_hardware(seconds: float) -> None:
    """Between SDK calls, let background recording poll and wake on cancellation."""
    active = _active.get()
    if active is None:
        time.sleep(seconds)
        return
    lock, cancelled = active
    lock.release()
    try:
        if cancelled.wait(seconds):
            raise asyncio.CancelledError
    finally:
        lock.acquire()


async def run_blocking(
    lock: threading.Lock, fn: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs
) -> _T:
    """The dispatcher owns the device until the worker has run its cleanup."""
    cancelled = threading.Event()

    def run() -> _T:
        with lock:
            token = _active.set((lock, cancelled))
            try:
                if cancelled.is_set():
                    raise asyncio.CancelledError
                return fn(*args, **kwargs)
            finally:
                _active.reset(token)

    # A plain future, not a task: loop shutdown cancels tasks but not the thread.
    worker = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancelled.set()
        # MCP uses AnyIO cancellation scopes. Keep the device serialized until
        # even a non-interruptible SDK call returns and finally blocks finish.
        with CancelScope(shield=True):
            while not worker.done():
                # wait() leaves the worker alone if this task is cancelled again.
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait({worker})
        if not worker.cancelled():
            worker.exception()  # mark it retrieved
        raise
