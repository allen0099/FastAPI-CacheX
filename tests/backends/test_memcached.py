import asyncio
import logging
import pickle
import socket
import sys
from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from fastapi_cachex import BackendProxy
from fastapi_cachex import cache
from fastapi_cachex import invalidate
from fastapi_cachex.backends import MemcachedBackend
from fastapi_cachex.backends.codec import encode_entry
from fastapi_cachex.backends.memcached import _CAS_MAX_RETRIES
from fastapi_cachex.backends.memcached import _DEAD_TIMEOUT
from fastapi_cachex.backends.memcached import _expiry
from fastapi_cachex.exceptions import BackendUnavailableError
from fastapi_cachex.exceptions import CacheXError
from fastapi_cachex.exceptions import ValueTooLargeError
from fastapi_cachex.lock import CacheLock
from fastapi_cachex.manager import CacheManager
from fastapi_cachex.types import CacheEntry
from fastapi_cachex.types import counter_entry
from fastapi_cachex.types import log_ref
from tests.live_servers import MEMCACHED_SERVER
from tests.live_servers import flush_memcached
from tests.live_servers import requires_memcached


def stubbed_backend() -> MemcachedBackend:
    """A fully constructed backend whose client is a stub.

    `HashClient` opens no socket until it is used, so `__init__` runs without
    a server. Going through the real constructor matters: bypassing it with
    `__new__` and setting attributes by hand would leave these tests driving a
    half-built object the moment `__init__` grows a new one.
    """
    backend = MemcachedBackend([MEMCACHED_SERVER])
    backend.client = MagicMock()
    return backend


def test_memcached_without_pymemcache(monkeypatch):
    """Test that MemcachedBackend raises an error when pymemcache is not installed."""
    # Remove pymemcache from sys.modules
    if "pymemcache" in sys.modules:
        del sys.modules["pymemcache"]

    # Also patch __import__ to raise ImportError for pymemcache
    orig_import = __import__

    def mock_import(name, *args, **kwargs):
        if name == "pymemcache":
            msg = "No module named 'pymemcache'"
            raise ImportError(msg)
        return orig_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", mock_import)

    with pytest.raises(CacheXError) as exc_info:
        MemcachedBackend(servers=["localhost:11211"])
    assert "pymemcache is not installed" in str(exc_info.value)


@pytest_asyncio.fixture
async def memcached_backend():
    backend = MemcachedBackend(servers=[MEMCACHED_SERVER])
    await flush_memcached(backend)
    return backend


@requires_memcached
def test_memcached_client_waits_for_write_acknowledgements() -> None:
    # With pooling, an unacknowledged write on one socket can still be in flight
    # while a read on another socket is served; every command must be replied to.
    backend = MemcachedBackend(servers=[MEMCACHED_SERVER])
    assert backend.client.use_pooling is True
    assert backend.client.default_kwargs["default_noreply"] is False


@requires_memcached
async def test_memcached_set_get(memcached_backend: MemcachedBackend):
    key = "test_key"
    value = CacheEntry(fingerprint="test_etag", content=b"test_content")
    ttl = 60

    await memcached_backend.set(key, value, ttl)
    retrieved_value = await memcached_backend.get(key)

    assert retrieved_value is not None
    assert retrieved_value.fingerprint == value.fingerprint
    assert retrieved_value.content == value.content


@requires_memcached
async def test_memcached_set_without_ttl(memcached_backend: MemcachedBackend):
    key = "test_key"
    value = CacheEntry(fingerprint="test_etag", content=b"test_content")

    await memcached_backend.set(key, value)
    retrieved_value = await memcached_backend.get(key)

    assert retrieved_value is not None
    assert retrieved_value.fingerprint == value.fingerprint
    assert retrieved_value.content == value.content


@requires_memcached
async def test_memcached_delete(memcached_backend: MemcachedBackend):
    key = "test_key"
    value = CacheEntry(fingerprint="test_etag", content=b"test_content")

    await memcached_backend.set(key, value)
    assert await memcached_backend.delete(key) is True
    retrieved_value = await memcached_backend.get(key)

    assert retrieved_value is None
    assert await memcached_backend.delete(key) is False


@requires_memcached
async def test_memcached_clear(memcached_backend: MemcachedBackend):
    key1 = "test_key1"
    value1 = CacheEntry(fingerprint="test_etag1", content=b"test_content1")
    key2 = "test_key2"
    value2 = CacheEntry(fingerprint="test_etag2", content=b"test_content2")

    await memcached_backend.set(key1, value1)
    await memcached_backend.set(key2, value2)
    with pytest.warns(RuntimeWarning, match=r"Memcached\.clear\(\) flushes ALL"):
        await memcached_backend.clear()

    retrieved_value1 = await memcached_backend.get(key1)
    retrieved_value2 = await memcached_backend.get(key2)

    assert retrieved_value1 is None
    assert retrieved_value2 is None


@requires_memcached
async def test_memcached_clear_path(memcached_backend: MemcachedBackend):
    # Set up test data
    path = "/test"
    value = CacheEntry(fingerprint="test_etag", content=b"test_value")

    # Store data directly at the path
    await memcached_backend.set(path, value)

    # Test clearing the exact path
    with pytest.warns(RuntimeWarning, match="does not support pattern-based"):
        cleared = await memcached_backend.clear_path(path, include_params=False)
    assert cleared == 1  # Should clear the exact path match

    # Verify the path is cleared
    result = await memcached_backend.get(path)
    assert result is None

    # Test include_params=True (should return 0 as this is not supported)
    with pytest.warns(RuntimeWarning, match="does not support pattern-based"):
        cleared = await memcached_backend.clear_path(path, include_params=True)
    assert cleared == 0  # Should return 0 as this operation is not supported


@requires_memcached
async def test_memcached_clear_path_not_match(memcached_backend: MemcachedBackend):
    # Set up test data
    path = "/test"
    value = CacheEntry(fingerprint="test_etag", content=b"test_value")

    # Store data directly at the path
    await memcached_backend.set(path, value)

    # Make sure there is no data at a different path
    other_path = "/other_path"
    other_value = await memcached_backend.get(other_path)  # This should return None
    assert other_value is None

    # Test clearing a non-matching path
    with pytest.warns(RuntimeWarning, match="does not support pattern-based"):
        cleared = await memcached_backend.clear_path(other_path, include_params=False)
    assert cleared == 0  # Should return 0 as the path does not match


@requires_memcached
async def test_memcached_clear_pattern(memcached_backend: MemcachedBackend):
    # Set up test data
    path = "/users/123"
    value = CacheEntry(fingerprint="test_etag", content=b"test_value")

    # Store some test data
    await memcached_backend.set(path, value)

    # Test pattern clearing (should always return 0 as not supported)
    with pytest.warns(RuntimeWarning, match="does not support pattern matching"):
        cleared = await memcached_backend.clear_pattern("/users/*")
    assert cleared == 0  # Should return 0 as pattern matching is not supported

    # Verify the original data still exists (as pattern matching is not supported)
    result = await memcached_backend.get(path)
    assert result is not None
    assert result.fingerprint == value.fingerprint


@requires_memcached
async def test_memcached_clear_path_warning(memcached_backend: MemcachedBackend):
    # Test that warning is raised when using include_params=True
    with pytest.warns(
        RuntimeWarning,
        match="Memcached backend does not support pattern-based key clearing",
    ):
        cleared = await memcached_backend.clear_path("/test", include_params=True)
    assert cleared == 0


@requires_memcached
async def test_memcached_clear_pattern_warning(memcached_backend: MemcachedBackend):
    # Test that warning is raised when using pattern matching
    with pytest.warns(
        RuntimeWarning,
        match="Memcached backend does not support pattern matching",
    ):
        cleared = await memcached_backend.clear_pattern("/users/*")
    assert cleared == 0


@requires_memcached
async def test_memcached_set_content_bytes(monkeypatch) -> None:
    """Test bytes content round-trip through set/get."""
    backend = MemcachedBackend(servers=[MEMCACHED_SERVER])
    await flush_memcached(backend)
    value = CacheEntry(fingerprint="c", content=b"bytes-content")

    await backend.set("bytes-key", value)
    out = await backend.get("bytes-key")
    assert out is not None
    assert out.fingerprint == value.fingerprint
    assert out.content == b"bytes-content"


@requires_memcached
async def test_memcached_get_invalid_and_missing_fields(
    memcached_backend: MemcachedBackend,
) -> None:
    """Cover get() error handling for invalid JSON and missing fields."""
    # Write invalid JSON directly into client
    raw_key = memcached_backend._make_key("invalid-json")
    memcached_backend.client.set(raw_key, b"not a json", expire=0)
    res = await memcached_backend.get("invalid-json")
    assert res is None

    # JSON missing required fields
    raw_key2 = memcached_backend._make_key("missing-fields")
    memcached_backend.client.set(raw_key2, b'{"some": "data"}', expire=0)
    res2 = await memcached_backend.get("missing-fields")
    assert res2 is None


async def test_memcached_clear_path_raises_when_the_server_is_unreachable() -> None:
    """A connection failure is not "nothing to clear" (#177).

    `clear_path()` used to return 0 for any exception, while `delete()` and
    every other method let it through.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    backend = MemcachedBackend(servers=[f"127.0.0.1:{closed_port}"])

    with (
        pytest.warns(RuntimeWarning, match="clear_path"),
        pytest.raises(ConnectionRefusedError),
    ):
        await backend.clear_path("/nope")


@pytest.mark.parametrize("include_params", [False, True])
async def test_memcached_clear_path_always_warns(include_params: bool) -> None:
    """Without the warning, `clear_path()` after a write fails silently (#320).

    Only ``include_params=True`` used to warn, yet the default call cannot
    match an HTTP route key either.
    """
    backend = stubbed_backend()
    backend.client.delete.return_value = False

    with pytest.warns(RuntimeWarning, match=r"invalidate\(request\)") as record:
        assert await backend.clear_path("/products/1", include_params) == 0

    assert record[0].filename == __file__


def _unreachable_backend() -> MemcachedBackend:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    return MemcachedBackend(servers=[f"127.0.0.1:{closed_port}"])


_ENTRY = CacheEntry(fingerprint="f", content=b"x")


async def _clear_path(backend: MemcachedBackend) -> int:
    """`clear_path()` warns on every call (#320), before it reaches the server."""
    with pytest.warns(RuntimeWarning, match="clear_path"):
        return await backend.clear_path("/k")


@pytest.mark.parametrize(
    "call",
    [
        lambda b: b.get("k"),
        lambda b: b.set("k", _ENTRY),
        lambda b: b.set_if_absent("k", _ENTRY),
        lambda b: b.increment("k"),
        lambda b: b.get_and_delete("k"),
        lambda b: b.delete_if_equals("k", _ENTRY),
        lambda b: b.expire_if_equals("k", _ENTRY, 5),
        lambda b: b.set_if_equals("k", _ENTRY, _ENTRY, 5),
        lambda b: b.delete_many(["a", "b"]),
        lambda b: b.delete("k"),
        _clear_path,
        lambda b: b.get_many(["a", "b"]),
        lambda b: b.set_many({"a": _ENTRY, "b": _ENTRY}),
    ],
    ids=[
        "get",
        "set",
        "set_if_absent",
        "increment",
        "get_and_delete",
        "delete_if_equals",
        "expire_if_equals",
        "set_if_equals",
        "delete_many",
        "delete",
        "clear_path",
        "get_many",
        "set_many",
    ],
)
async def test_memcached_keeps_raising_after_a_connection_failure(call) -> None:
    """A call right after a failed one raises instead of returning a default (#197).

    With pymemcache's default retries, `HashClient` answered every call to a
    server that had just failed with `None`/`False`/`0` for about a second, so
    `increment` returned 0 and `set` silently dropped the write.
    """
    backend = _unreachable_backend()
    with pytest.raises(ConnectionRefusedError):
        await backend.get("trip")

    with pytest.raises(Exception, match="All servers seem to be down"):
        await call(backend)


async def test_memcached_tries_a_failed_server_again_after_the_dead_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed server is not skipped for pymemcache's default 60 seconds (#197).

    The backend hands `_DEAD_TIMEOUT` to pymemcache, which times it with the
    real clock, so the test shortens it rather than wait the documented second.
    """
    assert _DEAD_TIMEOUT == 1  # the delay BACKENDS.md documents
    monkeypatch.setattr("fastapi_cachex.backends.memcached._DEAD_TIMEOUT", 0.05)
    backend = _unreachable_backend()
    with pytest.raises(ConnectionRefusedError):
        await backend.get("trip")

    await asyncio.sleep(0.1)

    with pytest.raises(ConnectionRefusedError):
        await backend.get("k")


async def test_memcached_calls_failing_at_once_raise_only_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent failures keep `HashClient`'s server tables consistent (#504).

    The backend calls the client from many threads, and pymemcache updates
    its failed and dead server tables without a lock. Calls failing together
    raised `KeyError`, `ValueError` or `RuntimeError` from those tables, and a
    server could leave the hash ring without being recorded as dead, so it
    was never tried again.
    """
    monkeypatch.setattr("fastapi_cachex.backends.memcached._DEAD_TIMEOUT", 0)
    ports = []
    for _ in range(2):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            ports.append(probe.getsockname()[1])
    backend = MemcachedBackend(servers=[f"127.0.0.1:{port}" for port in ports])
    # Switch threads as often as possible so the races show up at once.
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        results = await asyncio.gather(
            *(backend.get(f"k{i}") for i in range(2000)), return_exceptions=True
        )
    finally:
        sys.setswitchinterval(interval)

    odd = {repr(r) for r in results if not isinstance(r, BackendUnavailableError)}
    assert not odd
    client = backend.client
    in_ring = set(client.hasher.nodes)
    dead = {client._make_client_key(server) for server in client._dead_clients}
    # Each server is either in rotation or waiting to be tried again.
    assert in_ring | dead == {f"127.0.0.1:{port}" for port in ports}
    assert not in_ring & dead


def test_memcached_failed_server_skips_the_unlocked_failed_table() -> None:
    """A failed server never passes through `_failed_clients` (#504).

    `HashClient` reads that table without a lock. pymemcache wrote a failed
    server into it and removed it again, so a call reading it in between
    could find the entry and then get a `KeyError` reading it.
    """
    backend = _unreachable_backend()
    client = backend.client
    writes = []

    class Spy(dict[object, object]):
        def __setitem__(self, key, value):
            writes.append(key)
            super().__setitem__(key, value)

    client._failed_clients = Spy()
    server = next(iter(client.clients.values())).server

    client._mark_failed_server(server)

    assert not writes
    assert client.hasher.nodes == []
    assert server in client._dead_clients


@requires_memcached
async def test_memcached_clear_path_propagates_client_errors(
    monkeypatch,
    memcached_backend: MemcachedBackend,
) -> None:
    def boom(*args, **kwargs) -> None:
        msg = "delete failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(memcached_backend.client, "delete", boom)
    with (
        pytest.warns(RuntimeWarning, match="clear_path"),
        pytest.raises(RuntimeError, match="delete failed"),
    ):
        await memcached_backend.clear_path("/nope", include_params=False)


@requires_memcached
async def test_memcached_get_all_keys_empty(
    memcached_backend: MemcachedBackend,
) -> None:
    """Test get_all_keys returns empty list for Memcached (unsupported)."""
    await flush_memcached(memcached_backend)
    with pytest.warns(RuntimeWarning, match="does not support key enumeration"):
        keys = await memcached_backend.get_all_keys()
    # Memcached doesn't support key enumeration
    assert keys == []


@requires_memcached
async def test_memcached_get_all_keys_warning(
    memcached_backend: MemcachedBackend,
) -> None:
    """Test get_all_keys issues warning for Memcached."""
    with pytest.warns(
        RuntimeWarning,
        match="Memcached backend does not support key enumeration",
    ):
        keys = await memcached_backend.get_all_keys()
        assert keys == []


@requires_memcached
async def test_memcached_get_cache_data_empty(
    memcached_backend: MemcachedBackend,
) -> None:
    """Test get_cache_data returns empty dict for Memcached (unsupported)."""
    await flush_memcached(memcached_backend)
    with pytest.warns(RuntimeWarning, match="does not support key enumeration"):
        cache_data = await memcached_backend.get_cache_data()
    # Memcached doesn't support key enumeration
    assert cache_data == {}


@requires_memcached
async def test_memcached_get_cache_data_warning(
    memcached_backend: MemcachedBackend,
) -> None:
    """Test get_cache_data issues warning for Memcached."""
    with pytest.warns(
        RuntimeWarning,
        match="Memcached backend does not support key enumeration",
    ):
        cache_data = await memcached_backend.get_cache_data()
        assert cache_data == {}


@requires_memcached
async def test_memcached_concurrent_calls_do_not_share_a_socket(
    memcached_backend: MemcachedBackend,
) -> None:
    """Every call runs in a worker thread; the client must be thread-safe."""
    entries = {
        f"k{i}": CacheEntry(fingerprint=f"e{i}", content=f"v{i}".encode())
        for i in range(40)
    }

    await asyncio.gather(*(memcached_backend.set(k, v, 60) for k, v in entries.items()))
    results = await asyncio.gather(*(memcached_backend.get(k) for k in entries))

    assert results == list(entries.values())


@requires_memcached
async def test_memcached_increment_creates_then_adds(
    memcached_backend: MemcachedBackend,
) -> None:
    assert await memcached_backend.increment("hits") == 1
    assert await memcached_backend.increment("hits") == 2
    assert await memcached_backend.increment("hits", 5) == 7
    assert await memcached_backend.increment("hits", -3) == 4

    assert await memcached_backend.get("hits") == counter_entry(4)


@requires_memcached
async def test_memcached_increment_decrement_stops_at_zero(
    memcached_backend: MemcachedBackend,
) -> None:
    await memcached_backend.increment("floor", 2)

    assert await memcached_backend.increment("floor", -5) == 0
    assert await memcached_backend.increment("missing", -5) == 0


@requires_memcached
async def test_memcached_increment_honors_ttl(
    memcached_backend: MemcachedBackend,
) -> None:
    """The ttl of the first call sets the window; later ttls do not extend it.

    Memcached keeps time in whole seconds, so an item stored with exptime N
    lives somewhere between N - 1 and N + 1 seconds. ttl=2 keeps the counter
    alive across the next call, and polling with a deadline waits for expiry
    without depending on where the clock tick lands.
    """
    assert await memcached_backend.increment("window", ttl=2) == 1
    assert await memcached_backend.increment("window", ttl=3600) == 2

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while await memcached_backend.get("window") is not None:
        assert loop.time() < deadline, "counter outlived its 2 s window"
        await asyncio.sleep(0.2)

    assert await memcached_backend.increment("window", ttl=2) == 1


async def test_memcached_increment_only_maps_non_numeric_errors_to_not_a_counter() -> (
    None
):
    """Other client errors are about the request, not the stored value (#229)."""
    backend = stubbed_backend()
    # Looked up rather than imported: the tests do not import optional packages.
    client_error = sys.modules["pymemcache.exceptions"].MemcacheClientError
    backend.client.incr.side_effect = client_error(b"invalid numeric delta argument")

    with pytest.raises(client_error, match="invalid numeric delta argument"):
        await backend.increment("n")

    backend.client.incr.side_effect = client_error(
        b"cannot increment or decrement non-numeric value"
    )
    with pytest.raises(CacheXError, match="not a counter"):
        await backend.increment("n")


@requires_memcached
async def test_memcached_increment_rejects_a_cached_response(
    memcached_backend: MemcachedBackend,
) -> None:
    await memcached_backend.set("page", CacheEntry(fingerprint="e", content=b"<html>"))

    with pytest.raises(CacheXError, match="not a counter"):
        await memcached_backend.increment("page")


@requires_memcached
async def test_memcached_increment_is_atomic_under_concurrency(
    memcached_backend: MemcachedBackend,
) -> None:
    results = await asyncio.gather(
        *(memcached_backend.increment("race", ttl=60) for _ in range(30))
    )

    assert sorted(results) == list(range(1, 31))


@requires_memcached
async def test_memcached_get_and_delete_returns_then_removes(
    memcached_backend: MemcachedBackend,
) -> None:
    value = CacheEntry(fingerprint="e", content=b"once", media_type="text/plain")
    await memcached_backend.set("once", value, 60)

    assert await memcached_backend.get_and_delete("once") == value
    assert await memcached_backend.get_and_delete("once") is None
    assert await memcached_backend.get("once") is None


@requires_memcached
async def test_memcached_get_and_delete_loses_the_race_when_cas_reports_deletion(
    memcached_backend: MemcachedBackend, monkeypatch
) -> None:
    await memcached_backend.set("once", CacheEntry(fingerprint="e", content=b"x"), 60)
    monkeypatch.setattr(memcached_backend.client, "cas", lambda *a, **kw: None)

    assert await memcached_backend.get_and_delete("once") is None


async def test_memcached_get_and_delete_retries_on_concurrent_write() -> None:
    """When another writer updates the key before CAS, retry gets + cas."""
    backend = stubbed_backend()
    entry1 = CacheEntry(fingerprint="e1", content=b"first")
    entry2 = CacheEntry(fingerprint="e2", content=b"second")

    # First gets returns entry1 and token1; second gets returns entry2 and token2
    backend.client.gets.side_effect = [
        (encode_entry(entry1), b"101"),
        (encode_entry(entry2), b"102"),
    ]
    # First cas fails (writer changed key); second cas succeeds
    backend.client.cas.side_effect = [False, True]

    result = await backend.get_and_delete("key")

    assert result == entry2
    assert backend.client.gets.call_count == 2
    assert backend.client.cas.call_count == 2


async def test_memcached_get_and_delete_returns_none_when_key_deleted_before_cas() -> (
    None
):
    """When the key is deleted/expired between gets and cas, cas returns None."""
    backend = stubbed_backend()
    entry = CacheEntry(fingerprint="e", content=b"v")
    backend.client.gets.return_value = (encode_entry(entry), b"101")
    backend.client.cas.return_value = None

    result = await backend.get_and_delete("key")

    assert result is None
    assert backend.client.gets.call_count == 1
    assert backend.client.cas.call_count == 1


async def test_memcached_get_and_delete_exhausts_retries_when_writes_continue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When writers keep replacing the value, stop after max retries and raise."""
    backend = stubbed_backend()
    entry = CacheEntry(fingerprint="e", content=b"v")
    backend.client.gets.return_value = (encode_entry(entry), b"101")
    backend.client.cas.return_value = False

    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(
            CacheXError,
            match=f"Memcached get_and_delete exceeded {_CAS_MAX_RETRIES} attempts",
        ) as raised,
    ):
        await backend.get_and_delete("user@example.com")

    # The message reaches error logs: a digest of the key, never the key (#500).
    assert "user@example.com" not in str(raised.value)
    assert log_ref("user@example.com") in str(raised.value)
    # DEBUG has the key under the same digest.
    assert any(
        "GAVE UP" in r.getMessage()
        and log_ref("user@example.com") in r.getMessage()
        and "user@example.com" in r.getMessage()
        for r in caplog.records
    )

    assert backend.client.gets.call_count == _CAS_MAX_RETRIES
    assert backend.client.cas.call_count == _CAS_MAX_RETRIES


@requires_memcached
async def test_memcached_get_and_delete_live_concurrent_write_regression(
    memcached_backend: MemcachedBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulate a concurrent write between gets and cas against live Memcached."""
    initial = CacheEntry(fingerprint="e1", content=b"initial")
    updated = CacheEntry(fingerprint="e2", content=b"updated")
    await memcached_backend.set("race_key", initial, 60)

    original_gets = memcached_backend.client.gets
    overwrite_done = False

    def gets_with_concurrent_write(key, *args, **kwargs):
        nonlocal overwrite_done
        res = original_gets(key, *args, **kwargs)
        if not overwrite_done:
            overwrite_done = True
            # Simulate a concurrent writer replacing the value before cas runs
            memcached_backend.client.set(key, encode_entry(updated), 60)
        return res

    monkeypatch.setattr(memcached_backend.client, "gets", gets_with_concurrent_write)

    # get_and_delete should detect CAS mismatch on initial, retry, and return updated
    result = await memcached_backend.get_and_delete("race_key")
    assert result == updated
    # Key should now be deleted from memcached
    assert await memcached_backend.get("race_key") is None


@requires_memcached
async def test_memcached_get_and_delete_has_exactly_one_winner(
    memcached_backend: MemcachedBackend,
) -> None:
    value = CacheEntry(fingerprint="e", content=b"once")
    await memcached_backend.set("once", value, 60)

    results = await asyncio.gather(
        *(memcached_backend.get_and_delete("once") for _ in range(20))
    )

    assert results.count(value) == 1
    assert results.count(None) == 19


def test_legal_keys_are_left_alone() -> None:
    """Entries written by earlier versions must stay readable."""
    backend = stubbed_backend()

    assert backend._make_key("http:v3|http|GET|localhost|/users/1|") == (
        "fastapi_cachex:http:v3|http|GET|localhost|/users/1|"
    )


@pytest.mark.parametrize(
    "key",
    [
        "http:v3|http|GET|localhost|/foo bar|",  # ASGI percent-decodes the path
        "http:v3|http|GET|localhost|/café|",  # non-ASCII path
        "http:v3|http|GET|localhost|/x|\n",  # control character
        "http:v3|http|GET|localhost|/search|q=" + "a" * 400,  # over 250 bytes
    ],
)
def test_keys_memcached_would_refuse_are_hashed(key: str) -> None:
    """A key Memcached rejects becomes a digest instead of an exception."""
    backend = stubbed_backend()

    made = backend._make_key(key)

    assert made != f"fastapi_cachex:{key}"
    assert made.startswith("fastapi_cachex:")
    encoded = made.encode("utf-8")
    assert len(encoded) <= 250
    assert all(0x21 <= byte < 0x7F for byte in encoded)


@requires_memcached
@pytest.mark.parametrize(
    "key",
    [
        "http:v3|http|GET|localhost|/foo bar|",
        "http:v3|http|GET|localhost|/café|",
        "http:v3|http|GET|localhost|/search|q=" + "a" * 1024,
    ],
)
async def test_illegal_keys_round_trip_through_the_server(
    memcached_backend: MemcachedBackend, key: str
) -> None:
    """These used to raise MemcacheIllegalInputError straight out of `@cache`."""
    value = CacheEntry(fingerprint="e", content=b"content")

    await memcached_backend.set(key, value, 60)
    retrieved = await memcached_backend.get(key)

    assert retrieved is not None
    assert retrieved.content == b"content"

    await memcached_backend.delete(key)
    assert await memcached_backend.get(key) is None


async def test_ttl_beyond_thirty_days_is_sent_as_an_absolute_timestamp() -> None:
    """Memcached reads an exptime over 30 days as a Unix timestamp, not a duration."""
    import time

    backend = stubbed_backend()

    sixty_days = 60 * 24 * 60 * 60
    await backend.set("k", CacheEntry(fingerprint="e", content=b"v"), sixty_days)

    expire = backend.client.set.call_args[0][2]
    now = int(time.time())
    assert now < expire <= now + sixty_days + 5


@pytest.mark.parametrize(("ttl", "expected"), [(None, 0), (60, 60)])
async def test_short_ttls_stay_relative(ttl: int | None, expected: int) -> None:
    """Durations inside the boundary are passed straight through."""
    backend = stubbed_backend()

    await backend.set("k", CacheEntry(fingerprint="e", content=b"v"), ttl)

    assert backend.client.set.call_args[0][2] == expected


@requires_memcached
def test_cached_route_with_a_space_in_the_path_is_served() -> None:
    """End to end: the decoded path builds a key Memcached would have refused."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from fastapi_cachex.cache import cache
    from fastapi_cachex.proxy import BackendProxy

    backend = MemcachedBackend(servers=[MEMCACHED_SERVER])
    previous = BackendProxy.get()
    BackendProxy.set(backend)
    try:
        app = FastAPI()

        @app.get("/foo bar")
        @cache(ttl=60)
        async def spaced() -> dict[str, str]:
            return {"ok": "yes"}

        client = TestClient(app)

        first = client.get("/foo%20bar")
        second = client.get("/foo%20bar")

        assert first.status_code == 200
        assert second.status_code == 200
        assert second.json() == {"ok": "yes"}
    finally:
        BackendProxy.set(previous)


async def test_increment_reports_a_counter_that_vanished_mid_call() -> None:
    """ADD then INCR is two round-trips; the entry can expire in between.

    Memcached has no way to make the pair atomic, so `increment` retries a
    bounded number of times and then surfaces the loss instead of returning
    `None` as if it were a count.
    """
    backend = stubbed_backend()
    # INCR keeps missing: the key is gone again by the time each retry runs.
    backend.client.incr.return_value = None

    with pytest.raises(
        CacheXError,
        match=f"Counter vanished between ADD and INCR on each of {_CAS_MAX_RETRIES} attempts",
    ):
        await backend.increment("k", ttl=1)

    assert backend.client.add.call_count == _CAS_MAX_RETRIES
    # The first INCR, then one after every ADD.
    assert backend.client.incr.call_count == _CAS_MAX_RETRIES + 1


async def test_increment_retries_when_the_new_counter_expires_before_incr() -> None:
    """Issue #315: a ttl=1 counter can expire between its ADD and the INCR.

    Memcached's clock has one-second resolution, so the tick can land between
    the two. The counter expired inside its own window, so the retry starts
    a new window at `delta`.
    """
    backend = stubbed_backend()
    # Miss (no counter), miss (expired right after ADD), then the retry lands.
    backend.client.incr.side_effect = [None, None, 3]

    assert await backend.increment("k", 3, ttl=1) == 3

    assert backend.client.add.call_count == 2
    for call in backend.client.add.call_args_list:
        assert call.args == ("fastapi_cachex:k", b"0", 1)
    assert backend.client.incr.call_count == 3


@pytest.mark.parametrize("delta", [1, 5, 2**63 - 1])
async def test_memcached_undoes_and_reports_a_wrapped_increment(delta: int) -> None:
    # Memcached's INCR wraps past 2**64 - 1; the result is smaller than delta.
    backend = stubbed_backend()
    backend.client.incr.side_effect = [delta - 1, 2**64 - 1]

    with pytest.raises(CacheXError, match="overflow an unsigned 64-bit integer"):
        await backend.increment("k", delta)

    # The undo adds 2**64 - delta, which subtracts delta modulo 2**64.
    undo = backend.client.incr.call_args_list[1]
    assert undo.args[1] == 2**64 - delta


@pytest.mark.parametrize(("delta", "result"), [(1, 1), (5, 5), (5, 2**64 - 1)])
async def test_memcached_does_not_report_an_increment_that_did_not_wrap(
    delta: int, result: int
) -> None:
    backend = stubbed_backend()
    backend.client.incr.return_value = result

    assert await backend.increment("k", delta) == result
    assert backend.client.incr.call_count == 1


@requires_memcached
async def test_memcached_set_if_absent_stores_only_the_first_value(
    memcached_backend: MemcachedBackend,
):
    first = CacheEntry(fingerprint="lock", content=b"owner-a")
    second = CacheEntry(fingerprint="lock", content=b"owner-b")

    assert await memcached_backend.set_if_absent("slot", first, 60) is True
    assert await memcached_backend.set_if_absent("slot", second, 60) is False
    assert await memcached_backend.get("slot") == first


@requires_memcached
async def test_memcached_set_if_absent_applies_the_ttl(
    memcached_backend: MemcachedBackend,
):
    entry = CacheEntry(fingerprint="lock", content=b"owner-a")

    assert await memcached_backend.set_if_absent("slot", entry, 1) is True
    await asyncio.sleep(2.1)
    assert await memcached_backend.set_if_absent("slot", entry, 60) is True


@requires_memcached
async def test_memcached_set_if_absent_has_exactly_one_winner(
    memcached_backend: MemcachedBackend,
):
    results = await asyncio.gather(
        *(
            memcached_backend.set_if_absent(
                "slot", CacheEntry(fingerprint="lock", content=str(i).encode()), 60
            )
            for i in range(20)
        )
    )

    assert results.count(True) == 1
    winner = results.index(True)
    assert await memcached_backend.get("slot") == CacheEntry(
        fingerprint="lock", content=str(winner).encode()
    )


@requires_memcached
async def test_memcached_delete_if_equals_removes_only_a_matching_entry(
    memcached_backend: MemcachedBackend,
):
    mine = CacheEntry(fingerprint="lock", content=b"owner-a")
    theirs = CacheEntry(fingerprint="lock", content=b"owner-b")
    await memcached_backend.set("slot", theirs, 60)

    assert await memcached_backend.delete_if_equals("slot", mine) is False
    assert await memcached_backend.get("slot") == theirs

    assert await memcached_backend.delete_if_equals("slot", theirs) is True
    assert await memcached_backend.get("slot") is None
    assert await memcached_backend.delete_if_equals("slot", theirs) is False
    # The CAS-expired key is really gone: it can be claimed again at once.
    assert await memcached_backend.set_if_absent("slot", mine, 60) is True


@requires_memcached
async def test_memcached_delete_if_equals_matches_a_counter(
    memcached_backend: MemcachedBackend,
):
    await memcached_backend.increment("hits", 3)

    assert await memcached_backend.delete_if_equals("hits", counter_entry(2)) is False
    assert await memcached_backend.delete_if_equals("hits", counter_entry(3)) is True
    assert await memcached_backend.get("hits") is None


@requires_memcached
async def test_memcached_delete_if_equals_keeps_a_value_written_after_the_compare(
    memcached_backend: MemcachedBackend,
):
    """Between GETS and the CAS, another holder claims the key; the CAS token
    no longer matches, so the new holder's entry survives."""
    mine = CacheEntry(fingerprint="lock", content=b"owner-a")
    await memcached_backend.set("slot", mine, 60)

    client = memcached_backend.client
    original_gets = client.gets

    def gets_then_overwrite(key):
        result = original_gets(key)
        client.set(key, b'{"overwritten": true}', 60)
        return result

    client.gets = gets_then_overwrite
    try:
        assert await memcached_backend.delete_if_equals("slot", mine) is False
    finally:
        client.gets = original_gets

    raw = await asyncio.to_thread(client.get, memcached_backend._make_key("slot"))
    assert raw == b'{"overwritten": true}'


@requires_memcached
async def test_memcached_expire_if_equals_updates_ttl_only_when_matching(
    memcached_backend: MemcachedBackend,
):
    mine = CacheEntry(fingerprint="lock", content=b"owner-a")
    theirs = CacheEntry(fingerprint="lock", content=b"owner-b")
    await memcached_backend.set("slot", theirs, 30)

    assert await memcached_backend.expire_if_equals("slot", mine, 60) is False
    assert await memcached_backend.expire_if_equals("slot", theirs, 60) is True
    assert await memcached_backend.get("slot") == theirs
    assert await memcached_backend.expire_if_equals("missing", theirs, 60) is False


@requires_memcached
async def test_memcached_expire_if_equals_keeps_a_value_written_after_the_compare(
    memcached_backend: MemcachedBackend,
):
    mine = CacheEntry(fingerprint="lock", content=b"owner-a")
    await memcached_backend.set("slot", mine, 60)

    client = memcached_backend.client
    original_gets = client.gets

    def gets_then_overwrite(key):
        result = original_gets(key)
        client.set(key, b'{"overwritten": true}', 60)
        return result

    client.gets = gets_then_overwrite
    try:
        assert await memcached_backend.expire_if_equals("slot", mine, 120) is False
    finally:
        client.gets = original_gets

    raw = await asyncio.to_thread(client.get, memcached_backend._make_key("slot"))
    assert raw == b'{"overwritten": true}'


@requires_memcached
async def test_memcached_set_if_equals_stores_only_over_a_matching_entry(
    memcached_backend: MemcachedBackend,
):
    mine = CacheEntry(fingerprint="session", content=b"v1")
    theirs = CacheEntry(fingerprint="session", content=b"v2")
    new = CacheEntry(fingerprint="session", content=b"v3")
    await memcached_backend.set("slot", theirs, 30)

    assert await memcached_backend.set_if_equals("slot", mine, new, 60) is False
    assert await memcached_backend.get("slot") == theirs
    assert await memcached_backend.set_if_equals("slot", theirs, new, 60) is True
    assert await memcached_backend.get("slot") == new
    assert await memcached_backend.set_if_equals("slot", new, mine) is True
    assert await memcached_backend.get("slot") == mine
    assert await memcached_backend.set_if_equals("missing", theirs, new) is False
    assert await memcached_backend.get("missing") is None


@requires_memcached
@pytest.mark.parametrize("change", ["overwrite", "delete"])
async def test_memcached_set_if_equals_keeps_a_change_made_after_the_compare(
    memcached_backend: MemcachedBackend, change: str
):
    """A write or delete between GETS and CAS is not undone."""
    mine = CacheEntry(fingerprint="session", content=b"v1")
    new = CacheEntry(fingerprint="session", content=b"v3")
    await memcached_backend.set("slot", mine, 60)

    client = memcached_backend.client
    original_gets = client.gets

    def gets_then_change(key):
        result = original_gets(key)
        if change == "overwrite":
            client.set(key, b'{"overwritten": true}', 60)
        else:
            client.delete(key)
        return result

    client.gets = gets_then_change
    try:
        assert await memcached_backend.set_if_equals("slot", mine, new, 60) is False
    finally:
        client.gets = original_gets

    raw = await asyncio.to_thread(client.get, memcached_backend._make_key("slot"))
    assert raw == (b'{"overwritten": true}' if change == "overwrite" else None)


@requires_memcached
async def test_lock_lifecycle_with_memcached(
    memcached_backend: MemcachedBackend,
) -> None:
    lock1 = CacheLock("memcached_job", ttl=30, backend=memcached_backend)
    lock2 = CacheLock("memcached_job", ttl=30, backend=memcached_backend)

    assert await lock1.acquire(blocking=False) is True
    assert await lock2.acquire(blocking=False) is False
    assert await lock1.extend(60) is True
    assert await lock1.release() is True


def test_expiry_up_to_2038_is_sent_as_a_timestamp(monkeypatch) -> None:
    """Memcached reads exptime as a signed 32-bit int: 2**31 - 1 is the last second."""
    monkeypatch.setattr("fastapi_cachex.backends.memcached.time.time", lambda: 2e9)

    assert _expiry(2**31 - 1 - 2_000_000_000) == 2**31 - 1
    with pytest.raises(ValueError, match="expires after 2038-01-19"):
        _expiry(2**31 - 2_000_000_000)


@pytest.mark.parametrize(
    "operation",
    ["set", "set_if_absent", "increment", "expire_if_equals", "set_if_equals"],
)
async def test_ttl_past_2038_is_rejected_before_io(operation: str) -> None:
    """Such a write used to succeed while Memcached dropped the item at once (#229)."""
    backend = stubbed_backend()
    entry = CacheEntry(fingerprint="e", content=b"v")
    args: tuple[object, ...] = ("k",) if operation == "increment" else ("k", entry)
    if operation == "set_if_equals":
        args = ("k", entry, entry)

    with pytest.raises(ValueError, match="expires after 2038-01-19"):
        await getattr(backend, operation)(*args, ttl=2**31 - 1)
    assert isinstance(backend.client, MagicMock)
    assert backend.client.method_calls == []


@requires_memcached
async def test_memcached_delete_many_counts_only_existing_keys(
    memcached_backend: MemcachedBackend,
) -> None:
    """It used to report how many keys it was given, not how many it removed (#174)."""
    entry = CacheEntry(fingerprint="e", content=b"v")
    long_key = "k" * 300  # hashed by _make_key
    for key in ("dm-a", "dm-b", long_key, "dm-keep"):
        await memcached_backend.set(key, entry, 60)

    removed = await memcached_backend.delete_many(
        ["dm-a", "dm-b", long_key, "dm-a", "dm-missing"]
    )

    assert removed == 3
    for key in ("dm-a", "dm-b", long_key):
        assert await memcached_backend.get(key) is None
    assert await memcached_backend.get("dm-keep") == entry


async def test_memcached_delete_many_sends_each_namespaced_key_once() -> None:
    backend = stubbed_backend()
    backend.client.delete.side_effect = [True, False, True]
    long_key = "k" * 300

    assert await backend.delete_many(["a", "missing", "a", long_key]) == 2

    sent = [call.args[0] for call in backend.client.delete.call_args_list]
    assert sent == [
        backend._make_key("a"),
        backend._make_key("missing"),
        backend._make_key(long_key),
    ]
    assert all(
        call.kwargs == {"noreply": False}
        for call in backend.client.delete.call_args_list
    )


@pytest.mark.parametrize("present", [True, False])
async def test_memcached_delete_reports_what_the_server_answered(
    present: bool,
) -> None:
    backend = stubbed_backend()
    backend.client.delete.return_value = present

    assert await backend.delete("k") is present

    backend.client.delete.assert_called_once_with(backend._make_key("k"), noreply=False)


async def test_memcached_delete_many_with_no_keys_does_no_io() -> None:
    backend = stubbed_backend()

    assert await backend.delete_many([]) == 0
    assert backend.client.method_calls == []


def _stub_for_single_hop(backend: MemcachedBackend) -> None:
    """Script the stub so each operation takes its longest path."""
    entry = encode_entry(_ENTRY)
    # increment: INCR misses, ADD creates, INCR succeeds.
    backend.client.incr.side_effect = [None, 1]
    # get_and_delete: the first CAS loses to a writer, the second wins.
    # The *_if_equals calls read a match and CAS once.
    backend.client.gets.return_value = (entry, b"1")
    backend.client.cas.side_effect = [False, True]


@pytest.mark.parametrize(
    ("operation", "args"),
    [
        ("increment", ("k",)),
        ("get_and_delete", ("k",)),
        ("delete_if_equals", ("k", _ENTRY)),
        ("expire_if_equals", ("k", _ENTRY, 5)),
        ("set_if_equals", ("k", _ENTRY, _ENTRY, 5)),
        ("delete_many", (["a", "b", "c"],)),
    ],
)
async def test_memcached_multi_step_operations_take_one_thread_hop(
    operation: str, args: tuple[object, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each round trip used to be its own asyncio.to_thread call (#176)."""
    backend = stubbed_backend()
    _stub_for_single_hop(backend)
    hops = 0
    real_to_thread = asyncio.to_thread

    async def counting_to_thread(func, /, *a, **kw):
        nonlocal hops
        hops += 1
        return await real_to_thread(func, *a, **kw)

    monkeypatch.setattr(asyncio, "to_thread", counting_to_thread)

    await getattr(backend, operation)(*args)

    assert hops == 1
    assert len(backend.client.method_calls) > 1


async def test_memcached_aclose_closes_the_client() -> None:
    backend = stubbed_backend()

    async with backend as entered:
        assert entered is backend
    await backend.aclose()

    assert backend.client.close.call_count == 2


async def test_memcached_aclose_is_safe_to_repeat_without_a_connection() -> None:
    backend = MemcachedBackend([MEMCACHED_SERVER])

    await backend.aclose()
    await backend.aclose()


@requires_memcached
async def test_memcached_aclose_closes_every_pooled_socket() -> None:
    backend = MemcachedBackend([MEMCACHED_SERVER], key_prefix="cachex_aclose_test:")
    await backend.set("key", CacheEntry(fingerprint="f", content=b"v"))
    await backend.delete("key")
    pooled = [
        conn
        for server in backend.client.clients.values()
        for conn in server.client_pool.free
    ]
    assert pooled
    assert all(conn.sock is not None for conn in pooled)

    await backend.aclose()
    await backend.aclose()

    assert all(conn.sock is None for conn in pooled)
    assert all(
        not server.client_pool.free and not server.client_pool.used
        for server in backend.client.clients.values()
    )


@requires_memcached
async def test_memcached_invalidate_drops_what_clear_path_cannot(
    memcached_backend: MemcachedBackend,
) -> None:
    """The #320 report: after a write, only `invalidate()` removes the entry."""
    BackendProxy.set(memcached_backend)
    app = FastAPI()
    price = {"value": 9.99}

    @app.get("/products/1")
    @cache(ttl=60)
    async def product() -> dict[str, float]:
        return {"price": price["value"]}

    client = TestClient(app)
    client.get("/products/1")
    price["value"] = 5.0

    with pytest.warns(RuntimeWarning, match="clear_path"):
        assert await memcached_backend.clear_path("/products/1") == 0
    assert client.get("/products/1").json() == {"price": 9.99}

    request = StarletteRequest(
        {
            "type": "http",
            "method": "GET",
            "path": "/products/1",
            "query_string": b"",
            "headers": [(b"host", b"testserver")],
        }
    )
    assert await invalidate(request) is True
    assert client.get("/products/1").json() == {"price": 5.0}


async def test_unsupported_operation_warnings_name_the_callers_line() -> None:
    backend = stubbed_backend()

    with pytest.warns(RuntimeWarning, match="pattern matching") as record:
        await backend.clear_pattern("users:*")
    assert record[0].filename == __file__

    with pytest.warns(RuntimeWarning, match="key enumeration") as record:
        await backend.get_all_keys()
    assert record[0].filename == __file__


async def test_warnings_through_cache_manager_name_the_applications_line() -> None:
    # Called through CacheManager, the warning skips the library's frames
    # instead of pointing at manager.py.
    manager = CacheManager(stubbed_backend())

    with pytest.warns(RuntimeWarning, match="pattern matching") as record:
        assert await manager.clear_pattern("users:*") == 0
    assert record[0].filename == __file__

    with pytest.warns(RuntimeWarning, match="key enumeration") as record:
        assert await manager.clear() == 0
    assert record[0].filename == __file__


@pytest.mark.parametrize(
    "prefix",
    ["my app:", "tab\t", "café:", "nl\n", "x" * 250],
    ids=["space", "tab", "non-ascii", "newline", "250-bytes"],
)
def test_a_key_prefix_no_key_can_use_raises(prefix: str) -> None:
    """Every key, hashed or not, kept the prefix and was refused (#239)."""
    with pytest.raises(ValueError, match="key_prefix"):
        MemcachedBackend(servers=[MEMCACHED_SERVER], key_prefix=prefix)


def test_a_key_prefix_too_long_for_a_hashed_key_warns() -> None:
    with pytest.warns(UserWarning, match="187 bytes") as record:
        MemcachedBackend(servers=[MEMCACHED_SERVER], key_prefix="x" * 187)

    assert record[0].filename == __file__


@pytest.mark.parametrize("prefix", ["", "x" * 186, "app:v2|"])
def test_a_usable_key_prefix_is_accepted(prefix: str) -> None:
    # filterwarnings = error: a warning fails the test.
    assert (
        MemcachedBackend(servers=[MEMCACHED_SERVER], key_prefix=prefix).key_prefix
        == prefix
    )


@requires_memcached
async def test_the_longest_accepted_prefix_stores_a_hashed_key() -> None:
    backend = MemcachedBackend(servers=[MEMCACHED_SERVER], key_prefix="x" * 186)
    entry = CacheEntry(fingerprint="a", content=b"x")

    await backend.set("needs hashing " * 30, entry, ttl=60)

    assert await backend.get("needs hashing " * 30) == entry
    await backend.delete("needs hashing " * 30)


def test_memcached_timeouts_default_to_one_second() -> None:
    """As on the Redis backend; they were 5 seconds before 0.6.0 (#516)."""
    backend = MemcachedBackend([MEMCACHED_SERVER])

    assert backend.client.default_kwargs["connect_timeout"] == 1
    assert backend.client.default_kwargs["timeout"] == 1


def test_memcached_timeouts_reach_the_client() -> None:
    """They were fixed at 5 seconds (#502)."""
    backend = MemcachedBackend([MEMCACHED_SERVER], connect_timeout=0.5, timeout=3)

    assert backend.client.default_kwargs["connect_timeout"] == 0.5
    assert backend.client.default_kwargs["timeout"] == 3


@pytest.mark.parametrize("name", ["connect_timeout", "timeout"])
@pytest.mark.parametrize(
    ("value", "error"),
    [
        (0, ValueError),
        (-1, ValueError),
        (float("inf"), ValueError),
        (float("nan"), ValueError),
        (True, TypeError),
        ("1", TypeError),
        (None, TypeError),
    ],
)
def test_memcached_rejects_a_timeout_that_cannot_work(
    name: str, value: object, error: type[Exception]
) -> None:
    with pytest.raises(error, match=rf"^{name} must be "):
        MemcachedBackend([MEMCACHED_SERVER], **{name: value})  # type: ignore[arg-type]


_SECRET_KEY = "user:alice@example.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["set", "set_if_absent", "set_if_equals"])
async def test_memcached_refused_value_raises_value_too_large(method: str) -> None:
    """The server's refusal names the size and a key digest, on every writer (#261)."""
    from pymemcache.exceptions import MemcacheServerError

    backend = stubbed_backend()
    refusal = MemcacheServerError(b"object too large for cache")
    backend.client.set.side_effect = refusal
    backend.client.add.side_effect = refusal
    backend.client.cas.side_effect = refusal
    old = CacheEntry(fingerprint="etag", content=b"old")
    backend.client.gets.return_value = (encode_entry(old), b"1")
    entry = CacheEntry(fingerprint="etag", content=b"x" * 2048)
    args = (old, entry) if method == "set_if_equals" else (entry,)

    with pytest.raises(ValueTooLargeError) as excinfo:
        await getattr(backend, method)(_SECRET_KEY, *args, 60)

    error = excinfo.value
    # Still the client's own type, so an older `except` keeps catching it.
    assert isinstance(error, MemcacheServerError)
    assert error.__cause__ is refusal
    assert f"{len(encode_entry(entry))} bytes" in str(error)
    assert log_ref(_SECRET_KEY) in str(error)
    assert _SECRET_KEY not in str(error)
    restored = pickle.loads(pickle.dumps(error))  # noqa: S301 - our own bytes
    assert type(restored) is type(error)
    assert str(restored) == str(error)


@pytest.mark.asyncio
async def test_memcached_other_server_errors_are_left_alone() -> None:
    from pymemcache.exceptions import MemcacheServerError

    backend = stubbed_backend()
    backend.client.set.side_effect = MemcacheServerError(b"out of memory")

    with pytest.raises(MemcacheServerError) as excinfo:
        await backend.set("k", CacheEntry(fingerprint="etag", content=b"x"))

    assert type(excinfo.value) is MemcacheServerError


@requires_memcached
@pytest.mark.asyncio
async def test_memcached_server_refuses_a_value_over_its_item_size(
    memcached_backend: MemcachedBackend,
) -> None:
    """Against a real server: the backend, and `CacheManager` on top of it."""
    small = CacheEntry(fingerprint="etag", content=b"old")
    entry = CacheEntry(fingerprint="etag", content=b"x" * (2 * 1024 * 1024))
    await memcached_backend.set("big", small)

    # A refused ADD leaves the value that was there.
    with pytest.raises(ValueTooLargeError):
        await memcached_backend.set_if_absent("big", entry)
    assert await memcached_backend.get("big") == small
    # A refused SET makes the server drop it (documented in BACKENDS.md).
    with pytest.raises(ValueTooLargeError):
        await memcached_backend.set("big", entry)
    assert await memcached_backend.get("big") is None
    with pytest.raises(ValueTooLargeError):
        await CacheManager(memcached_backend).set("big", "x" * (2 * 1024 * 1024))


# --- get_many / set_many (#249) ---


async def test_memcached_get_many_sends_each_namespaced_key_once() -> None:
    backend = stubbed_backend()
    long_key = "k" * 300  # hashed by _make_key
    backend.client.get_many.return_value = {
        backend._make_key("a"): encode_entry(_ENTRY),
        backend._make_key(long_key): encode_entry(_ENTRY),
        backend._make_key("junk"): b"not an entry",
    }

    found = await backend.get_many(["a", "missing", "a", long_key, "junk"])

    assert found == {"a": _ENTRY, long_key: _ENTRY}
    backend.client.get_many.assert_called_once_with(
        [backend._make_key(key) for key in ("a", "missing", long_key, "junk")]
    )


@pytest.mark.parametrize(("ttl", "exptime"), [(None, 0), (60, 60)])
async def test_memcached_set_many_sends_one_acknowledged_batch(
    ttl: int | None, exptime: int
) -> None:
    backend = stubbed_backend()
    long_key = "k" * 300
    other = CacheEntry(fingerprint="other", content=b"y")

    await backend.set_many({"a": _ENTRY, long_key: other}, ttl=ttl)

    backend.client.set_many.assert_called_once_with(
        {
            backend._make_key("a"): encode_entry(_ENTRY),
            backend._make_key(long_key): encode_entry(other),
        },
        exptime,
        noreply=False,
    )


async def test_memcached_set_many_sends_a_long_ttl_as_a_timestamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("fastapi_cachex.backends.memcached.time.time", lambda: 1.8e9)
    backend = stubbed_backend()

    await backend.set_many({"a": _ENTRY}, ttl=60 * 24 * 60 * 60)

    assert backend.client.set_many.call_args.args[1] == _expiry(60 * 24 * 60 * 60)


async def test_memcached_empty_batches_do_no_io() -> None:
    backend = stubbed_backend()

    assert await backend.get_many([]) == {}
    await backend.set_many({})
    assert backend.client.method_calls == []


async def test_memcached_set_many_refused_value_names_the_largest() -> None:
    from pymemcache.exceptions import MemcacheServerError

    backend = stubbed_backend()
    refusal = MemcacheServerError(b"object too large for cache")
    backend.client.set_many.side_effect = refusal
    big = CacheEntry(fingerprint="etag", content=b"x" * 2048)

    with pytest.raises(ValueTooLargeError) as excinfo:
        await backend.set_many({"small": _ENTRY, _SECRET_KEY: big, "small2": _ENTRY})

    assert excinfo.value.__cause__ is refusal
    assert f"{len(encode_entry(big))} bytes" in str(excinfo.value)
    assert log_ref(_SECRET_KEY) in str(excinfo.value)
    assert _SECRET_KEY not in str(excinfo.value)


@requires_memcached
async def test_memcached_set_many_is_not_atomic(
    memcached_backend: MemcachedBackend,
) -> None:
    """A refused value does not take the rest of the batch with it."""
    big = CacheEntry(fingerprint="etag", content=b"x" * (2 * 1024 * 1024))

    with pytest.raises(ValueTooLargeError):
        await memcached_backend.set_many({"first": _ENTRY, "big": big})

    assert await memcached_backend.get_many(["first", "big"]) == {"first": _ENTRY}
    # The connection the refusal came in on is not reused half-read.
    await memcached_backend.set_many({"after": _ENTRY}, ttl=60)
    assert await memcached_backend.get_many(["after"]) == {"after": _ENTRY}


async def test_manager_clear_warning_says_nothing_was_cleared() -> None:
    """The warning names the caller's clear(), not only get_all_keys() (#630).

    No server needed: get_all_keys() warns before any I/O, and nothing is
    deleted.
    """
    backend = MemcachedBackend(servers=["127.0.0.1:9"])
    try:
        with pytest.warns(RuntimeWarning, match=r"CacheManager\.clear\(\)"):
            assert await CacheManager(backend=backend).clear() == 0
    finally:
        await backend.aclose()
