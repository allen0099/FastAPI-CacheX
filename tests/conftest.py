import asyncio
import gc
import logging
import os
import time
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from fastapi_cachex import manager
from fastapi_cachex import set_enabled
from fastapi_cachex import set_event_handler
from fastapi_cachex import set_vary_secret
from fastapi_cachex._coalesce import _IN_FLIGHT
from fastapi_cachex._coalesce import _REFRESHING
from fastapi_cachex._throttle import _failure_log
from fastapi_cachex.backends import MemcachedBackend
from fastapi_cachex.backends import memory
from fastapi_cachex.backends.base import BaseCacheBackend
from fastapi_cachex.backends.base import _warned_fallbacks
from fastapi_cachex.backends.memory import MemoryBackend
from fastapi_cachex.backends.redis import AsyncRedisCacheBackend
from fastapi_cachex.manager_proxy import CacheManagerProxy
from fastapi_cachex.proxy import BackendProxy

# A developer's shell or a CI image may set it; every `MemoryBackend()` would
# then warn, and `filterwarnings = error` would fail the whole suite (#395).
# The tests of that warning set it themselves.
os.environ.pop("WEB_CONCURRENCY", None)

_PENDING_TASK_MESSAGE = "Task was destroyed but it is pending!"


class _PendingTaskHandler(logging.Handler):
    """Record every "Task was destroyed but it is pending!" asyncio logs.

    asyncio reports such a task through its logger, not as a warning, so
    `filterwarnings = ["error"]` never fails on it (#295). It is logged when
    the garbage collector frees the task, often during an unrelated test.
    """

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.reports: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if message.startswith(_PENDING_TASK_MESSAGE):
            running = os.environ.get("PYTEST_CURRENT_TEST", "outside any test")
            self.reports.append((running, message))


_pending_tasks = _PendingTaskHandler()


def pytest_configure(config: pytest.Config) -> None:
    logging.getLogger("asyncio").addHandler(_pending_tasks)


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run if any test left a pending task behind.

    Collecting here makes a task that is still waiting for the garbage
    collector report now, so the check does not depend on when it runs.
    """
    gc.collect()
    logging.getLogger("asyncio").removeHandler(_pending_tasks)
    if _pending_tasks.reports:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: Any) -> None:
    if not _pending_tasks.reports:
        return
    terminalreporter.section("asyncio tasks destroyed while pending", red=True)
    terminalreporter.line(
        "A test left an asyncio task pending on a loop that no longer runs it. "
        "The test named below is only where the garbage collector freed it; "
        "rerun with PYTHONASYNCIODEBUG=1 to see where the task was created."
    )
    for running, message in _pending_tasks.reports:
        terminalreporter.line(f"\nfreed during: {running}\n{message}")


# Every proxy is a process-wide singleton, so whatever one test installs is
# still installed for the next one.
_PROXIES = (CacheManagerProxy,)


@pytest_asyncio.fixture
async def memory_backend():
    backend = MemoryBackend()
    backend._ensure_cleanup_started()  # Start cleanup task
    yield backend
    backend.stop_cleanup()  # Stop cleanup task


@pytest.fixture(autouse=True)
async def setup_default_backend() -> AsyncGenerator[None, None]:
    """Auto-use fixture to set MemoryBackend as default for all tests.

    Async so that its teardown runs on the test's loop while that loop is
    still open; see `close_memory_backends`.
    """
    backend = MemoryBackend()
    backend._ensure_cleanup_started()
    BackendProxy.set(backend)
    yield
    await backend.aclose()
    # A leader that never finished (a test that failed midway) must not leave
    # a future of this loop for a later test to wait on.
    _IN_FLIGHT.clear()
    _REFRESHING.clear()
    set_event_handler(None)


@pytest.fixture(autouse=True)
async def close_memory_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[None, None]:
    """Stop the cleanup task of every `MemoryBackend` a test builds.

    A backend starts its cleanup task on the first operation, on the test's
    loop. pytest-asyncio 1.x runs each test in an `asyncio.Runner`, which
    cancels leftover tasks before it closes the loop; 0.26 (our floor, run by
    the `lowest` tox env) closes the loop without cancelling them. Such a task
    stays pending for good and is reported as "Task was destroyed but it is
    pending!" when collected (#295). Closing each backend here, on the test's
    loop, finishes its task on either version.

    Like `close_network_clients`, this records backends in `__new__`,
    including ones the library builds itself, such as the fallback backend.
    """
    opened: list[MemoryBackend] = []

    def record(cls: type[Any], *args: Any, **kwargs: Any) -> Any:
        backend = object.__new__(cls)
        opened.append(backend)
        return backend

    monkeypatch.setattr(MemoryBackend, "__new__", record)
    yield
    for backend in opened:
        if hasattr(backend, "_cleanup_task"):  # missing if the constructor raised
            await backend.aclose()


@pytest.fixture(autouse=True)
async def close_network_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[None, None]:
    """Close every Redis and Memcached client a test opens, when it ends.

    A client a test drops without `aclose()` keeps its sockets until the
    garbage collector finds it, often during a later test. The
    `ResourceWarning` then fails whichever test that is.
    Recording each backend as it is built and closing it here keeps every
    socket inside the test that opened it.

    `__new__` records rather than `__init__`, so the constructor's warnings
    still point at the test that called it.

    Clients are recognised by the module of their type or one of its bases
    (the Memcached backend subclasses pymemcache's client) rather than with
    `isinstance`, so this file imports neither optional client library, and
    a mock a test swapped in is left alone.
    """
    opened: list[AsyncRedisCacheBackend | MemcachedBackend] = []

    def record(cls: type[Any], *args: Any, **kwargs: Any) -> Any:
        backend = object.__new__(cls)
        opened.append(backend)
        return backend

    for cls in (AsyncRedisCacheBackend, MemcachedBackend):
        monkeypatch.setattr(cls, "__new__", record)
    yield
    for backend in opened:
        # Missing if the constructor raised; a test may swap in a mock.
        client_types = type(getattr(backend, "client", None)).__mro__
        if any(
            t.__module__.startswith(("redis.", "pymemcache.")) for t in client_types
        ):
            await backend.aclose()


@pytest.fixture(autouse=True)
def reset_proxy_singletons():
    """Clear the remaining proxy singletons around every test.

    `BackendProxy` has `setup_default_backend`; `CacheManagerProxy` had
    nothing, so a test that failed before reaching its own cleanup left its
    manager installed for every test that ran afterwards.
    """
    for proxy in _PROXIES:
        proxy.set(None)
    # On for every test, whatever the developer's shell exports (#557).
    set_enabled(True)
    # Off for every test, for the same reason (#638).
    set_vary_secret(None)
    # Each test sees the once-per-class non-atomic warning afresh (#579).
    _warned_fallbacks.clear()
    _failure_log.clear()
    yield
    for proxy in _PROXIES:
        proxy.set(None)


class Clock:
    """The wall clock the library reads, moved by hand instead of by sleeping."""

    def __init__(self) -> None:
        self.now = time.time()

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        self.advance(seconds)
        await asyncio.sleep(0)

    async def wait(self, seconds: float, backend: BaseCacheBackend) -> None:
        """Let `seconds` pass as far as `backend` can tell.

        A live server expires keys on its own clock, which this one cannot
        move, so for anything but the memory backend the time really passes.
        """
        self.advance(seconds)
        if not isinstance(backend, MemoryBackend):
            await asyncio.sleep(seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    """Point every time read behind a TTL or expiry check at a `Clock`.

    That is `time.time()` in the memory backend and the monotonic clock and
    sleep of `CacheManager`. Live servers keep real time.
    """
    clock = Clock()
    monkeypatch.setattr(memory, "time", SimpleNamespace(time=clock.time))
    monkeypatch.setattr(manager, "_monotonic", clock.monotonic)
    monkeypatch.setattr(manager, "_sleep", clock.sleep)
    return clock
