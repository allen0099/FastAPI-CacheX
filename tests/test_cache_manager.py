"""Tests for CacheManager application-level caching."""

import asyncio
import dataclasses
import enum
import functools
import itertools
import logging
import time
from collections import deque
from collections.abc import AsyncGenerator
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from functools import partial
from io import BytesIO
from typing import Annotated
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import RootModel
from pydantic import Secret
from pydantic import SecretBytes
from pydantic import SecretStr
from pydantic import ValidationError
from pydantic import computed_field
from pydantic import field_serializer

from fastapi_cachex.backends.base import BaseCacheBackend
from fastapi_cachex.backends.memory import MemoryBackend
from fastapi_cachex.dependencies import get_app_cache
from fastapi_cachex.exceptions import BackendNotFoundError
from fastapi_cachex.exceptions import CacheXError
from fastapi_cachex.exceptions import LockTimeoutError
from fastapi_cachex.lock import CacheLock
from fastapi_cachex.manager import CacheManager
from fastapi_cachex.manager_proxy import CacheManagerProxy
from fastapi_cachex.proxy import BackendProxy
from fastapi_cachex.types import CacheEntry
from fastapi_cachex.types import log_ref
from tests.conftest import Clock
from tests.live_servers import MEMCACHED_SERVER
from tests.live_servers import REDIS_HOST
from tests.live_servers import REDIS_PORT
from tests.live_servers import flush_memcached
from tests.live_servers import requires_memcached
from tests.live_servers import requires_redis
from tests.live_servers import requires_redis_package


@pytest_asyncio.fixture(
    params=[
        pytest.param("memory", id="MemoryBackend"),
        pytest.param(
            "redis",
            id="RedisBackend",
            marks=[requires_redis, requires_redis_package],
        ),
    ]
)
async def cache_manager(request: Any) -> AsyncGenerator[CacheManager, Any]:
    """Create a CacheManager instance with different backends.

    Parametrized to run against MemoryBackend (always) and RedisBackend
    (only when Redis is available).
    """
    backend_type = request.param

    if backend_type == "memory":
        mem_backend = MemoryBackend()
        mem_backend._ensure_cleanup_started()
        backend: BaseCacheBackend = mem_backend
    else:  # redis
        from fastapi_cachex.backends import AsyncRedisCacheBackend

        backend = AsyncRedisCacheBackend(
            host=REDIS_HOST,
            port=REDIS_PORT,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            key_prefix="test_cache_manager:",
        )

    BackendProxy.set(backend)
    manager = CacheManager()

    yield manager

    await backend.clear()
    if backend_type == "memory" and isinstance(backend, MemoryBackend):
        backend.stop_cleanup()


# --- Round-trip serialization -------------------------------------------------


async def test_set_get_roundtrip_dict(cache_manager: CacheManager) -> None:
    """A dict value round-trips through set/get."""
    value = {"a": 1, "b": [1, 2, 3]}
    await cache_manager.set("key", value)
    assert await cache_manager.get("key") == value


async def test_set_get_roundtrip_list(cache_manager: CacheManager) -> None:
    """A list value round-trips through set/get."""
    value = [1, "two", 3.0, None]
    await cache_manager.set("key", value)
    assert await cache_manager.get("key") == value


async def test_set_get_roundtrip_str(cache_manager: CacheManager) -> None:
    """A plain string value round-trips through set/get."""
    await cache_manager.set("key", "hello")
    assert await cache_manager.get("key") == "hello"


async def test_set_get_roundtrip_int(cache_manager: CacheManager) -> None:
    """An int value round-trips through set/get."""
    await cache_manager.set("key", 42)
    assert await cache_manager.get("key") == 42


async def test_set_get_roundtrip_bool(cache_manager: CacheManager) -> None:
    """Bool values round-trip through set/get without collapsing to 0/1."""
    await cache_manager.set("key_true", value=True)
    await cache_manager.set("key_false", value=False)
    assert await cache_manager.get("key_true") is True
    assert await cache_manager.get("key_false") is False


async def test_set_get_roundtrip_none_value(cache_manager: CacheManager) -> None:
    """Explicitly caching None as a value is distinguishable from a cache miss."""
    await cache_manager.set("key", None)
    assert await cache_manager.has("key") is True
    assert await cache_manager.get("key", default="MISSING") is None


# --- Missing keys / defaults ---------------------------------------------------


async def test_get_missing_key_returns_default(cache_manager: CacheManager) -> None:
    """get() on a missing key returns None by default."""
    assert await cache_manager.get("nope") is None


async def test_get_missing_key_returns_custom_default(
    cache_manager: CacheManager,
) -> None:
    """get() on a missing key returns the provided default."""
    assert await cache_manager.get("nope", default="fallback") == "fallback"


# --- get_or_set -----------------------------------------------------------------


async def test_get_or_set_hit_does_not_call_factory(
    cache_manager: CacheManager,
) -> None:
    """get_or_set() returns the cached value without invoking factory on a hit."""
    await cache_manager.set("key", "existing")
    calls = 0

    def factory() -> str:
        nonlocal calls
        calls += 1
        return "from_factory"

    result = await cache_manager.get_or_set("key", factory)

    assert result == "existing"
    assert calls == 0


async def test_get_or_set_miss_calls_sync_factory_and_caches(
    cache_manager: CacheManager,
) -> None:
    """get_or_set() calls a sync factory on a miss and caches the result."""
    calls = 0

    def factory() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"computed": 1}

    result = await cache_manager.get_or_set("nope", factory)

    assert result == {"computed": 1}
    assert calls == 1
    assert await cache_manager.get("nope") == {"computed": 1}


async def test_get_or_set_miss_calls_async_factory_and_caches(
    cache_manager: CacheManager,
) -> None:
    """get_or_set() calls an async factory on a miss and caches the result."""
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        return "async_value"

    result = await cache_manager.get_or_set("nope", factory)

    assert result == "async_value"
    assert calls == 1
    assert await cache_manager.get("nope") == "async_value"


@pytest.mark.parametrize("wrap", ["lambda", "partial"])
async def test_get_or_set_awaits_a_sync_callable_returning_an_awaitable(
    cache_manager: CacheManager, wrap: str
) -> None:
    """The documented `lambda: load_user(42)` form must store the result, not the coroutine."""

    async def load_user(user_id: int) -> dict[str, int]:
        return {"id": user_id}

    factory = (lambda: load_user(42)) if wrap == "lambda" else partial(load_user, 42)

    result = await cache_manager.get_or_set("user", factory)

    assert result == {"id": 42}
    assert await cache_manager.get("user") == {"id": 42}


async def test_get_or_set_honors_ttl_on_created_value(
    cache_manager: CacheManager, clock: Clock
) -> None:
    """get_or_set() applies the given ttl to a newly created value."""
    result = await cache_manager.get_or_set("key", lambda: "value", ttl=1)
    assert result == "value"
    assert await cache_manager.get("key") == "value"

    await clock.wait(1.2, cache_manager.backend)

    assert await cache_manager.get("key") is None


async def test_get_or_set_treats_corrupted_content_as_miss(
    memory_backend: MemoryBackend,
) -> None:
    """get_or_set() calls factory when stored content can't be decoded."""
    manager = CacheManager(backend=memory_backend)
    cache_key = f"{manager.key_prefix}bad"
    entry = CacheEntry(fingerprint="x", content=b"not valid json")
    await memory_backend.set(cache_key, entry, ttl=60)

    result = await manager.get_or_set("bad", lambda: "repaired")

    assert result == "repaired"
    assert await manager.get("bad") == "repaired"


@pytest.mark.parametrize(
    ("value", "decoded"),
    [
        pytest.param((1, 2), [1, 2], id="tuple"),
        pytest.param({1: "a"}, {"1": "a"}, id="int-keyed-dict"),
        pytest.param(
            {"items": [(1, {2: (3,)})], "n": None},
            {"items": [[1, {"2": [3]}]], "n": None},
            id="nested",
        ),
    ],
)
async def test_get_or_set_miss_returns_the_value_a_hit_returns(
    cache_manager: CacheManager, value: Any, decoded: Any
) -> None:
    """get_or_set() returns the JSON round-tripped value on a miss, like a hit."""
    miss = await cache_manager.get_or_set("key", lambda: value)
    hit = await cache_manager.get_or_set("key", lambda: pytest.fail("factory ran"))

    assert miss == decoded
    assert hit == decoded
    assert type(miss) is type(hit)


async def test_get_or_set_miss_encodes_the_value_once(
    memory_backend: MemoryBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_or_set() serialises the factory's value once and stores those bytes."""
    manager = CacheManager(backend=memory_backend)
    encoded: list[Any] = []
    original = CacheManager._encode

    def counting_encode(value: Any) -> CacheEntry:
        encoded.append(value)
        return original(value)

    monkeypatch.setattr(CacheManager, "_encode", staticmethod(counting_encode))

    result = await manager.get_or_set("key", lambda: (1, 2))

    assert encoded == [(1, 2)]
    assert result == [1, 2]
    stored = await memory_backend.get(f"{manager.key_prefix}key")
    assert stored is not None
    assert stored.content == b"[1, 2]"


async def test_get_or_set_non_json_serializable_raises_and_stores_nothing(
    cache_manager: CacheManager,
) -> None:
    """get_or_set() raises TypeError after factory runs and leaves the key free."""
    calls = 0

    def factory() -> object:
        nonlocal calls
        calls += 1
        return object()

    with pytest.raises(TypeError):
        await cache_manager.get_or_set("key", factory)

    assert calls == 1
    assert not await cache_manager.has("key")


async def test_decode_failure_warning_logs_a_digest_not_the_key(
    memory_backend: MemoryBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """Keys often embed e-mails or user IDs: the full key is logged at DEBUG only."""
    manager = CacheManager(backend=memory_backend)
    key = "user:alice@example.com"
    entry = CacheEntry(fingerprint="x", content=b"not valid json")
    await memory_backend.set(f"{manager.key_prefix}{key}", entry, ttl=60)

    with caplog.at_level(logging.DEBUG, logger="fastapi_cachex.manager"):
        assert await manager.get(key) is None

    [warning] = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert "alice" not in warning
    assert f"key_ref={log_ref(key)}" in warning
    assert any(
        r.levelno == logging.DEBUG and f"key={key}" in r.getMessage()
        for r in caplog.records
    )


async def test_a_typed_read_of_another_shape_names_the_type(
    memory_backend: MemoryBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """Valid JSON that fails `type_` is not logged as corrupt data (#630)."""

    class Point(BaseModel):
        x: int

    manager = CacheManager(backend=memory_backend)
    await manager.set("p", {"y": 1})

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"):
        assert await manager.get("p", type_=Point) is None
        assert await manager.get("p", type_=list[int]) is None

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("does not match type_=" in w and "Point" in w for w in warnings)
    assert not any("Failed to decode" in w for w in warnings)


async def test_corrupt_data_under_type_is_still_a_decode_failure(
    memory_backend: MemoryBackend, caplog: pytest.LogCaptureFixture
) -> None:
    """pydantic reports invalid JSON as a ValidationError too (#630)."""
    manager = CacheManager(backend=memory_backend)
    entry = CacheEntry(fingerprint="x", content=b"not valid json")
    await memory_backend.set(f"{manager.key_prefix}k", entry, ttl=60)

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"):
        assert await manager.get("k", type_=int) is None

    [warning] = [r.getMessage() for r in caplog.records]
    assert warning.startswith("Failed to decode cached value")


async def test_a_number_past_the_int_digit_limit_is_a_miss(
    memory_backend: MemoryBackend,
) -> None:
    """``json.loads`` raises ``ValueError``, not ``JSONDecodeError`` (#636)."""
    manager = CacheManager(backend=memory_backend)
    entry = CacheEntry(fingerprint="x", content=b"1" * 5000)
    await memory_backend.set(f"{manager.key_prefix}k", entry, ttl=60)

    assert await manager.get("k", default="d") == "d"
    assert await manager.get_many(["k"]) == {}


# --- add ------------------------------------------------------------------------


async def test_add_stores_when_key_is_free(cache_manager: CacheManager) -> None:
    """add() stores the value and reports it when nothing holds the key."""
    assert await cache_manager.add("event:1", {"sent": True}) is True
    assert await cache_manager.get("event:1") == {"sent": True}


async def test_add_keeps_the_existing_value(cache_manager: CacheManager) -> None:
    """add() never overwrites: the first value stays and the call reports False."""
    await cache_manager.set("event:1", "first")

    assert await cache_manager.add("event:1", "second") is False
    assert await cache_manager.get("event:1") == "first"


async def test_add_concurrent_callers_have_exactly_one_winner(
    cache_manager: CacheManager,
) -> None:
    """The check and the write are atomic, so only one concurrent add() succeeds."""
    results = await asyncio.gather(
        *(cache_manager.add("event:1", n) for n in range(20))
    )

    assert results.count(True) == 1
    # The stored value is the winner's, not a later caller's.
    assert await cache_manager.get("event:1") == results.index(True)


async def test_add_ttl_expires_the_claim(
    cache_manager: CacheManager, clock: Clock
) -> None:
    """An explicit ttl applies, and once it lapses the key can be added again."""
    assert await cache_manager.add("event:1", "first", ttl=1) is True
    assert await cache_manager.add("event:1", "second", ttl=1) is False

    await clock.wait(1.2, cache_manager.backend)

    assert await cache_manager.add("event:1", "third") is True
    assert await cache_manager.get("event:1") == "third"


async def test_add_uses_default_ttl(
    memory_backend: MemoryBackend, clock: Clock
) -> None:
    """add() without an explicit ttl falls back to the manager's default_ttl."""
    manager = CacheManager(backend=memory_backend, default_ttl=1)
    assert await manager.add("event:1", "value") is True

    clock.advance(1.2)

    assert await manager.get("event:1") is None


async def test_add_treats_undecodable_content_as_present(
    memory_backend: MemoryBackend,
) -> None:
    """Unlike get(), add() sees a corrupted entry as an existing key."""
    manager = CacheManager(backend=memory_backend)
    entry = CacheEntry(fingerprint="x", content=b"not valid json")
    await memory_backend.set(f"{manager.key_prefix}bad", entry, ttl=60)

    assert await manager.add("bad", "value") is False
    assert await manager.get("bad", default="fallback") == "fallback"


async def test_add_non_json_serializable_raises_type_error(
    cache_manager: CacheManager,
) -> None:
    """add() raises TypeError like set(), and leaves the key free."""
    with pytest.raises(TypeError):
        await cache_manager.add("event:1", object())

    assert await cache_manager.has("event:1") is False


# --- delete / has ---------------------------------------------------------------


async def test_delete_existing_key_returns_true(cache_manager: CacheManager) -> None:
    """delete() returns True when the key existed."""
    await cache_manager.set("key", "value")
    assert await cache_manager.delete("key") is True
    assert await cache_manager.get("key") is None


async def test_delete_nonexistent_key_returns_false(
    cache_manager: CacheManager,
) -> None:
    """delete() returns False when the key never existed."""
    assert await cache_manager.delete("nope") is False


async def test_has_existing_key_true(cache_manager: CacheManager) -> None:
    """has() returns True for an existing key."""
    await cache_manager.set("key", "value")
    assert await cache_manager.has("key") is True


async def test_has_missing_key_false(cache_manager: CacheManager) -> None:
    """has() returns False for a missing key."""
    assert await cache_manager.has("nope") is False


# --- TTL --------------------------------------------------------------------------


async def test_ttl_expiry(cache_manager: CacheManager, clock: Clock) -> None:
    """A value set with a short ttl expires and is no longer retrievable."""
    await cache_manager.set("key", "value", ttl=1)
    assert await cache_manager.get("key") == "value"

    await clock.wait(1.2, cache_manager.backend)

    assert await cache_manager.get("key") is None


async def test_default_ttl_used_when_not_specified(
    memory_backend: MemoryBackend, clock: Clock
) -> None:
    """set() without an explicit ttl uses the manager's default_ttl."""
    BackendProxy.set(memory_backend)
    manager = CacheManager(default_ttl=1)

    await manager.set("key", "value")
    assert await manager.get("key") == "value"

    clock.advance(1.2)

    assert await manager.get("key") is None


async def test_explicit_ttl_overrides_default_ttl(
    memory_backend: MemoryBackend, clock: Clock
) -> None:
    """An explicit ttl on set() overrides a long default_ttl."""
    BackendProxy.set(memory_backend)
    manager = CacheManager(default_ttl=3600)

    await manager.set("key", "value", ttl=1)
    clock.advance(1.2)

    assert await manager.get("key") is None


# --- Key prefixing ------------------------------------------------------------


async def test_default_key_prefix_is_cache_colon() -> None:
    """The default key_prefix is 'cache:'."""
    assert CacheManager().key_prefix == "cache:"


async def test_key_prefix_isolation(memory_backend: MemoryBackend) -> None:
    """Two managers with different key_prefix values don't see each other's keys."""
    manager_a = CacheManager(backend=memory_backend, key_prefix="a:")
    manager_b = CacheManager(backend=memory_backend, key_prefix="b:")

    await manager_a.set("key", "from_a")

    assert await manager_a.get("key") == "from_a"
    assert await manager_b.get("key") is None


# --- clear / clear_prefix ------------------------------------------------------


async def test_clear_prefix_removes_only_matching_keys(
    memory_backend: MemoryBackend,
) -> None:
    """clear_prefix() removes manager keys but leaves unrelated backend keys."""
    manager = CacheManager(backend=memory_backend, key_prefix="cache:")
    await manager.set("a", 1)
    await manager.set("b", 2)

    unrelated_entry = CacheEntry(fingerprint="x", content=b'"unrelated"')
    await memory_backend.set("unrelated:key", unrelated_entry, ttl=None)

    removed = await manager.clear_prefix()

    assert removed == 2
    assert await manager.get("a") is None
    assert await manager.get("b") is None
    assert await memory_backend.get("unrelated:key") is not None


async def test_clear_prefix_does_not_count_expired_keys(
    cache_manager: CacheManager,
) -> None:
    """Every backend reports the same count for the same live keys (#178)."""
    await cache_manager.set("kept", 1)
    await cache_manager.set("lapsed", 2, ttl=60)
    backend = cache_manager.backend
    key = "cache:lapsed"
    if isinstance(backend, MemoryBackend):
        backend.cache[key].expiry = time.time() - 1
    else:
        await backend.client.pexpire(backend._make_key(key), 1)  # type: ignore[attr-defined]
        await asyncio.sleep(0.01)

    assert await cache_manager.clear_prefix() == 1


async def test_clear_prefix_with_subprefix_argument(
    memory_backend: MemoryBackend,
) -> None:
    """clear_prefix(prefix) only clears keys under that sub-namespace."""
    manager = CacheManager(backend=memory_backend, key_prefix="cache:")
    await manager.set("users:1", "alice")
    await manager.set("users:2", "bob")
    await manager.set("other:1", "carol")

    removed = await manager.clear_prefix("users:")

    assert removed == 2
    assert await manager.get("users:1") is None
    assert await manager.get("users:2") is None
    assert await manager.get("other:1") == "carol"


async def test_clear_removes_all_manager_keys(memory_backend: MemoryBackend) -> None:
    """clear() wipes all keys under this manager's own namespace only."""
    manager = CacheManager(backend=memory_backend, key_prefix="cache:")
    await manager.set("a", 1)
    await manager.set("b", 2)

    other_entry = CacheEntry(fingerprint="x", content=b'"other"')
    await memory_backend.set("other_namespace:untouched", other_entry, ttl=None)

    removed = await manager.clear()

    assert removed == 2
    assert await manager.get("a") is None
    assert await memory_backend.get("other_namespace:untouched") is not None


async def test_clear_pattern_delegates_to_backend_within_namespace(
    memory_backend: MemoryBackend,
) -> None:
    """clear_pattern() matches glob patterns relative to the manager's key_prefix."""
    manager = CacheManager(backend=memory_backend, key_prefix="cache:")
    await manager.set("user:1", "alice")
    await manager.set("user:2", "bob")
    await manager.set("post:1", "hello")

    removed = await manager.clear_pattern("user:*")

    assert removed == 2
    assert await manager.get("user:1") is None
    assert await manager.get("user:2") is None
    assert await manager.get("post:1") == "hello"


# --- Serialization errors ----------------------------------------------------


async def test_set_non_json_serializable_raises_type_error(
    cache_manager: CacheManager,
) -> None:
    """set() propagates TypeError for a non-JSON-serializable value."""
    with pytest.raises(TypeError):
        await cache_manager.set("key", object())


async def test_get_with_corrupted_backend_content_returns_default(
    memory_backend: MemoryBackend,
) -> None:
    """get() returns the default when stored content isn't valid JSON."""
    manager = CacheManager(backend=memory_backend)
    cache_key = f"{manager.key_prefix}bad"
    entry = CacheEntry(fingerprint="x", content=b"not valid json")
    await memory_backend.set(cache_key, entry, ttl=60)

    assert await manager.get("bad", default="fallback") == "fallback"


async def test_get_with_non_utf8_content_returns_default(
    memory_backend: MemoryBackend,
) -> None:
    """get() returns the default when stored content isn't valid UTF-8."""
    manager = CacheManager(backend=memory_backend)
    cache_key = f"{manager.key_prefix}bad"
    entry = CacheEntry(fingerprint="x", content=b"\xff\xfe non-utf8")
    await memory_backend.set(cache_key, entry, ttl=60)

    assert await manager.get("bad", default="fallback") == "fallback"


# --- Construction / backend resolution -----------------------------------------


async def test_manager_accepts_explicit_backend() -> None:
    """CacheManager(backend=...) uses the provided backend without touching BackendProxy."""
    backend = MemoryBackend()
    backend._ensure_cleanup_started()

    try:
        BackendProxy.set(None)

        manager = CacheManager(backend=backend)
        assert manager.backend is backend

        await manager.set("key", "value")
        assert await manager.get("key") == "value"
    finally:
        backend.stop_cleanup()
        await backend.clear()


async def test_manager_falls_back_to_backend_proxy(
    memory_backend: MemoryBackend,
) -> None:
    """CacheManager() with no backend argument uses BackendProxy.get()."""
    BackendProxy.set(memory_backend)
    proxy_backend = BackendProxy.get()

    manager = CacheManager()

    assert manager.backend is proxy_backend

    await manager.set("key", "value")
    assert await manager.get("key") == "value"


def test_manager_raises_when_no_backend_configured() -> None:
    """CacheManager() raises BackendNotFoundError if no backend is configured."""
    BackendProxy.set(None)
    try:
        with pytest.raises(BackendNotFoundError):
            CacheManager()
    finally:
        BackendProxy.set(MemoryBackend())


async def test_multiple_managers_independent_key_prefixes_same_backend(
    memory_backend: MemoryBackend,
) -> None:
    """Two managers sharing one backend but different prefixes don't collide."""
    manager_a = CacheManager(backend=memory_backend, key_prefix="feature_a:")
    manager_b = CacheManager(backend=memory_backend, key_prefix="feature_b:")

    await manager_a.set("shared_name", "value_a")
    await manager_b.set("shared_name", "value_b")

    assert await manager_a.get("shared_name") == "value_a"
    assert await manager_b.get("shared_name") == "value_b"


# --- CacheManagerProxy ----------------------------------------------------------


def test_cache_manager_proxy_get_set(memory_backend: MemoryBackend) -> None:
    """CacheManagerProxy.set()/.get() round-trip a CacheManager instance."""
    manager = CacheManager(backend=memory_backend)
    CacheManagerProxy.set(manager)
    try:
        assert CacheManagerProxy.get() is manager
    finally:
        CacheManagerProxy.set(None)


def test_cache_manager_proxy_raises_when_unset() -> None:
    """CacheManagerProxy.get() raises BackendNotFoundError when unset."""
    CacheManagerProxy.set(None)
    with pytest.raises(BackendNotFoundError):
        CacheManagerProxy.get()


# --- get_app_cache dependency ---------------------------------------------------


def test_get_app_cache_lazily_creates_default(memory_backend: MemoryBackend) -> None:
    """get_app_cache() lazily creates and registers a default CacheManager."""
    BackendProxy.set(memory_backend)
    CacheManagerProxy.set(None)
    try:
        manager = get_app_cache()
        assert isinstance(manager, CacheManager)
        assert CacheManagerProxy.get() is manager
    finally:
        CacheManagerProxy.set(None)


def test_get_app_cache_reuses_existing_proxy_instance(
    memory_backend: MemoryBackend,
) -> None:
    """get_app_cache() reuses an already-set CacheManagerProxy instance."""
    existing = CacheManager(backend=memory_backend)
    CacheManagerProxy.set(existing)
    try:
        assert get_app_cache() is existing
    finally:
        CacheManagerProxy.set(None)


# --- Stampede protection (get_or_set) --------------------------------------------


async def test_stampede_protection_default_on(
    memory_backend: MemoryBackend,
) -> None:
    """By default (lock=True since 0.4.0, #280), concurrent misses run factory once."""
    manager = CacheManager(backend=memory_backend)
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return "data"

    results = await asyncio.gather(
        manager.get_or_set("key", factory),
        manager.get_or_set("key", factory),
    )
    assert manager.lock is True
    assert list(results) == ["data", "data"]
    assert calls == 1


async def test_stampede_protection_manager_lock_false(
    memory_backend: MemoryBackend,
) -> None:
    """With lock=False, concurrent misses for the same key each invoke factory."""
    manager = CacheManager(backend=memory_backend, lock=False)
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return "data"

    results = await asyncio.gather(
        manager.get_or_set("key", factory),
        manager.get_or_set("key", factory),
    )
    assert list(results) == ["data", "data"]
    assert calls == 2


async def test_stampede_protection_explicit_lock_false_overrides_manager(
    memory_backend: MemoryBackend,
) -> None:
    """An explicit lock=False on get_or_set overrides manager.lock=True."""
    manager = CacheManager(backend=memory_backend, lock=True)
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return "data"

    results = await asyncio.gather(
        manager.get_or_set("key", factory, lock=False),
        manager.get_or_set("key", factory, lock=False),
    )
    assert list(results) == ["data", "data"]
    assert calls == 2


async def test_stampede_protection_manager_default_lock(
    memory_backend: MemoryBackend,
) -> None:
    """When manager has lock=True, get_or_set without lock parameter uses locking."""
    manager = CacheManager(backend=memory_backend, lock=True)
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return "computed"

    results = await asyncio.gather(
        manager.get_or_set("key", factory),
        manager.get_or_set("key", factory),
        manager.get_or_set("key", factory),
    )
    assert list(results) == ["computed", "computed", "computed"]
    assert calls == 1


async def test_stampede_protection_single_winner_concurrent_misses(
    memory_backend: MemoryBackend,
) -> None:
    """Concurrent calls with lock=True execute factory once, and all callers get the value."""
    manager = CacheManager(backend=memory_backend)
    calls = 0

    async def slow_factory() -> dict[str, int]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"count": 42}

    results = await asyncio.gather(
        *[manager.get_or_set("hot_key", slow_factory, lock=True) for _ in range(8)]
    )
    assert all(r == {"count": 42} for r in results)
    assert calls == 1
    assert await manager.get("hot_key") == {"count": 42}


async def test_stampede_protection_winner_rechecks_cache(
    memory_backend: MemoryBackend,
) -> None:
    """Winner re-checks the cache after acquiring lock and does not run factory if populated."""
    manager = CacheManager(backend=memory_backend)
    calls = 0

    def factory() -> str:
        nonlocal calls
        calls += 1
        return "from_factory"

    # Pre-populate cache directly before get_or_set
    await manager.set("recheck_key", "pre_existing")

    result = await manager.get_or_set("recheck_key", factory, lock=True)
    assert result == "pre_existing"
    assert calls == 0


async def test_stampede_protection_winner_exception_releases_lock(
    memory_backend: MemoryBackend,
) -> None:
    """If the winner's factory raises, the lock is released in finally, allowing a waiter to take over."""
    manager = CacheManager(backend=memory_backend)
    calls = 0

    async def failing_factory() -> str:
        nonlocal calls
        calls += 1
        msg = "factory failure"
        raise ValueError(msg)

    async def succeeding_factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return "recovered"

    task1 = asyncio.create_task(
        manager.get_or_set("fail_key", failing_factory, lock=True)
    )
    # Ensure task1 starts first and acquires lock
    await asyncio.sleep(0.005)
    task2 = asyncio.create_task(
        manager.get_or_set("fail_key", succeeding_factory, lock=True)
    )

    with pytest.raises(ValueError, match="factory failure"):
        await task1

    result2 = await task2
    assert result2 == "recovered"
    assert calls == 2
    assert await manager.get("fail_key") == "recovered"


async def test_stampede_protection_crashed_winner_timeout_fallback(
    memory_backend: MemoryBackend,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If winner holds lock indefinitely, waiter times out, logs warning, and computes value."""
    manager = CacheManager(backend=memory_backend)

    # Acquire lock directly, simulating a crashed winner that never released
    lock = CacheLock(
        name=manager._cache_key("stuck_key"),
        ttl=10,
        backend=memory_backend,
    )
    assert await lock.acquire(blocking=False) is True

    calls = 0

    def factory() -> str:
        nonlocal calls
        calls += 1
        return "fallback_value"

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"):
        result = await manager.get_or_set(
            "stuck_key",
            factory,
            lock=True,
            wait_timeout=1.0,
            raise_on_timeout=False,
        )

        await manager.delete("stuck_key")
        # At most one such warning a minute (#659).
        await manager.get_or_set("stuck_key", factory, wait_timeout=1.0)

    assert result == "fallback_value"
    assert calls == 2
    assert [
        "Cache stampede wait timeout exceeded" in r.getMessage() for r in caplog.records
    ] == [True]
    await lock.release()


async def test_stampede_protection_crashed_winner_timeout_raises(
    memory_backend: MemoryBackend,
    clock: Clock,
) -> None:
    """If raise_on_timeout=True and wait_timeout elapses, LockTimeoutError is raised."""
    manager = CacheManager(backend=memory_backend)

    # Simulate crashed lock holder
    lock = CacheLock(
        name=manager._cache_key("timeout_key"),
        ttl=10,
        backend=memory_backend,
    )
    assert await lock.acquire(blocking=False) is True

    with pytest.raises(LockTimeoutError, match="timed out") as exc_info:
        await manager.get_or_set(
            "timeout_key",
            lambda: "value",
            lock=True,
            wait_timeout=1.0,
            raise_on_timeout=True,
        )

    assert isinstance(exc_info.value, TimeoutError)
    assert isinstance(exc_info.value, LockTimeoutError)
    await lock.release()


async def test_stampede_protection_crashed_winner_single_takeover(
    memory_backend: MemoryBackend,
) -> None:
    """When a winner crashes with default wait_timeout=None, waiters wait and exactly one takes over."""
    manager = CacheManager(backend=memory_backend, lock=True, lock_ttl=1)
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        return "recovered"

    # Simulate crashed lock holder
    crashed_lock = CacheLock(
        name=manager._cache_key("crashed_key"), ttl=1, backend=memory_backend
    )
    assert await crashed_lock.acquire(blocking=False) is True

    # 10 concurrent misses: with wait_timeout=None, they do not time out at t=1.
    # When crashed_lock expires at 1s, one waiter acquires the lock, executes factory once,
    # and populates the cache. The other 9 waiters receive the cached value.
    results = await asyncio.wait_for(
        asyncio.gather(
            *(manager.get_or_set("crashed_key", factory) for _ in range(10))
        ),
        timeout=10,
    )
    assert list(results) == ["recovered"] * 10
    assert calls == 1
    assert await manager.get("crashed_key") == "recovered"


async def test_stampede_protection_reentrancy_same_key(
    memory_backend: MemoryBackend,
) -> None:
    """A factory recursively calling get_or_set on the same key skips locking and avoids deadlock."""
    manager = CacheManager(backend=memory_backend, lock=True)
    calls = 0

    async def outer_factory() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        inner = await manager.get_or_set("recursive", lambda: {"inner": 1})
        return {"outer": inner}

    result = await manager.get_or_set("recursive", outer_factory)
    assert result == {"outer": {"inner": 1}}
    assert calls == 1


async def test_stampede_protection_reentrancy_different_keys(
    memory_backend: MemoryBackend,
) -> None:
    """A factory calling get_or_set on a different key acquires a lock for that key normally."""
    manager = CacheManager(backend=memory_backend, lock=True)

    async def outer_factory() -> dict[str, str]:
        inner = await manager.get_or_set("child", lambda: "child_val")
        return {"parent": inner}

    result = await manager.get_or_set("parent", outer_factory)
    assert result == {"parent": "child_val"}
    assert await manager.get("child") == "child_val"
    assert await manager.get("parent") == {"parent": "child_val"}


async def test_stampede_protection_ordering_store_before_release(
    memory_backend: MemoryBackend,
) -> None:
    """The winner stores the value in backend before releasing the lock."""
    import unittest.mock

    manager = CacheManager(backend=memory_backend)
    release_observed_cache: list[bool] = []

    original_release = CacheLock.release

    async def tracking_release(self_lock: CacheLock) -> bool:
        has_val = await memory_backend.get(manager._cache_key("order_key")) is not None
        release_observed_cache.append(has_val)
        return await original_release(self_lock)

    with unittest.mock.patch.object(CacheLock, "release", tracking_release):
        await manager.get_or_set("order_key", lambda: "stored_val", lock=True)

    assert release_observed_cache == [True]


async def test_stampede_protection_non_json_serializable_releases_lock(
    memory_backend: MemoryBackend,
) -> None:
    """Non-JSON-serializable value raises TypeError and releases lock without corrupting cache."""
    manager = CacheManager(backend=memory_backend)

    with pytest.raises(TypeError):
        await manager.get_or_set("bad_val", object, lock=True)

    lock = CacheLock(name=manager._cache_key("bad_val"), backend=memory_backend)
    assert await lock.locked() is False
    assert await manager.get("bad_val") is None

    assert (
        await manager.get_or_set("bad_val", lambda: "recovered", lock=True)
        == "recovered"
    )


async def test_stampede_protection_validation(memory_backend: MemoryBackend) -> None:
    """Validation rejects invalid lock_ttl, wait_timeout, and lock settings."""
    with pytest.raises(TypeError, match="lock must be a bool"):
        CacheManager(backend=memory_backend, lock="no")  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="lock must be a bool"):
        CacheManager(backend=memory_backend, lock=1)  # type: ignore[arg-type]

    # None meant "not chosen" in 0.3.x; the manager-wide default is a bool now.
    with pytest.raises(TypeError, match="lock must be a bool, got None"):
        CacheManager(backend=memory_backend, lock=None)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="ttl must be a positive number"):
        CacheManager(backend=memory_backend, lock_ttl=0)

    with pytest.raises(ValueError, match="ttl must be a positive number"):
        CacheManager(backend=memory_backend, lock_ttl=-10)

    with pytest.raises(ValueError, match="lock_ttl must be a positive int, got None"):
        CacheManager(backend=memory_backend, lock_ttl=None)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="ttl must be an int"):
        CacheManager(backend=memory_backend, lock_ttl=1.5)  # type: ignore[arg-type]

    manager = CacheManager(backend=memory_backend, lock=False)

    with pytest.raises(TypeError, match="lock must be a bool or None"):
        await manager.get_or_set("key", lambda: 1, lock="yes")  # type: ignore[call-overload]

    with pytest.raises(TypeError, match="lock must be a bool or None"):
        await manager.get_or_set("key", lambda: 1, lock=1)  # type: ignore[call-overload]

    with pytest.raises(ValueError, match="ttl must be a positive number"):
        await manager.get_or_set("key", lambda: 1, lock_ttl=0)

    with pytest.raises(TypeError, match="ttl must be an int"):
        await manager.get_or_set("key", lambda: 1, lock_ttl=1.5)  # type: ignore[call-overload]

    with pytest.raises(ValueError, match="wait_timeout must be greater than zero"):
        await manager.get_or_set("key", lambda: 1, wait_timeout=0)

    with pytest.raises(ValueError, match="wait_timeout must be greater than zero"):
        await manager.get_or_set("key", lambda: 1, wait_timeout=-1.0)

    with pytest.raises(TypeError, match="wait_timeout"):
        await manager.get_or_set("key", lambda: 1, wait_timeout=True)

    with pytest.raises(TypeError, match="wait_timeout"):
        await manager.get_or_set("key", lambda: 1, wait_timeout="5")  # type: ignore[call-overload]


async def test_stampede_protection_module_clock_and_sleep_hooks(
    memory_backend: MemoryBackend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module-level _sleep and _monotonic hooks advance simulated time without real-world delay."""
    virtual_time = 0.0
    sleep_calls: list[float] = []

    def fake_monotonic() -> float:
        return virtual_time

    async def fake_sleep(duration: float) -> None:
        nonlocal virtual_time
        sleep_calls.append(duration)
        virtual_time += duration
        await asyncio.sleep(0)

    from fastapi_cachex import manager as manager_module

    monkeypatch.setattr(manager_module, "_sleep", fake_sleep)
    monkeypatch.setattr(manager_module, "_monotonic", fake_monotonic)

    manager = CacheManager(backend=memory_backend)

    lock = CacheLock(
        name=manager._cache_key("tick_key"), ttl=10, backend=memory_backend
    )
    assert await lock.acquire(blocking=False) is True

    start_real = time.monotonic()
    result = await manager.get_or_set(
        "tick_key",
        lambda: "after_timeout",
        lock=True,
        wait_timeout=1.0,
        raise_on_timeout=False,
    )
    elapsed_real = time.monotonic() - start_real

    assert elapsed_real < 0.2
    assert result == "after_timeout"
    assert len(sleep_calls) >= 1
    assert virtual_time >= 1.0
    await lock.release()


async def test_stampede_protection_release_failure_logged_not_propagated(
    memory_backend: MemoryBackend,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed lock release logs a warning and does not overwrite the computed result."""
    import unittest.mock

    manager = CacheManager(backend=memory_backend)

    async def failing_release(_self: CacheLock) -> bool:
        msg = "backend release failure"
        raise RuntimeError(msg)

    with (
        unittest.mock.patch.object(CacheLock, "release", failing_release),
        caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"),
    ):
        result = await manager.get_or_set("release_fail", lambda: "success", lock=True)
        # At most one such warning a minute (#659).
        await manager.get_or_set("release_fail_2", lambda: "success", lock=True)

    assert result == "success"
    assert [
        "Failed to release stampede protection lock" in r.getMessage()
        for r in caplog.records
    ] == [True]


async def test_stampede_protection_release_failure_preserves_factory_exception(
    memory_backend: MemoryBackend,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """If factory raises and lock release also fails, the factory exception is preserved."""
    import unittest.mock

    manager = CacheManager(backend=memory_backend)

    async def failing_release(_self: CacheLock) -> bool:
        msg = "backend release failure"
        raise RuntimeError(msg)

    def failing_factory() -> None:
        msg = "factory exception"
        raise ValueError(msg)

    with (
        unittest.mock.patch.object(CacheLock, "release", failing_release),
        caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"),
        pytest.raises(ValueError, match="factory exception"),
    ):
        await manager.get_or_set("release_fail_factory", failing_factory, lock=True)

    assert any(
        "Failed to release stampede protection lock" in r.getMessage()
        for r in caplog.records
    )


@asynccontextmanager
async def _stampede_backend_context(
    backend_name: str,
) -> AsyncGenerator[BaseCacheBackend, None]:
    backend: BaseCacheBackend
    if backend_name == "memory":
        backend = MemoryBackend()
        backend._ensure_cleanup_started()
    elif backend_name == "redis":
        from fastapi_cachex.backends import AsyncRedisCacheBackend

        backend = AsyncRedisCacheBackend(
            host=REDIS_HOST,
            port=REDIS_PORT,
            socket_timeout=1.0,
            socket_connect_timeout=1.0,
            key_prefix="test_stampede:",
        )
    else:
        from fastapi_cachex.backends import MemcachedBackend

        backend = MemcachedBackend(
            servers=[MEMCACHED_SERVER],
            key_prefix="test_stampede:",
        )

    BackendProxy.set(backend)
    try:
        yield backend
    finally:
        if backend_name == "memcached":
            from fastapi_cachex.backends import MemcachedBackend

            if isinstance(backend, MemcachedBackend):
                await flush_memcached(backend)
        else:
            await backend.clear()
        if backend_name == "memory" and isinstance(backend, MemoryBackend):
            backend.stop_cleanup()
        await backend.aclose()


_STAMPEDE_BACKEND_PARAMS = [
    pytest.param("memory", id="MemoryBackend"),
    pytest.param(
        "redis",
        id="RedisBackend",
        marks=[requires_redis, requires_redis_package],
    ),
    pytest.param(
        "memcached",
        id="MemcachedBackend",
        marks=[requires_memcached],
    ),
]


@pytest.mark.parametrize("backend_name", _STAMPEDE_BACKEND_PARAMS)
async def test_stampede_protection_across_backends(backend_name: str) -> None:
    """Stampede protection works across Memory, Redis, and Memcached backends."""
    async with _stampede_backend_context(backend_name) as backend:
        manager = CacheManager(backend=backend)
        calls = 0

        async def expensive_factory() -> dict[str, str]:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return {"status": "ok"}

        results = await asyncio.gather(
            manager.get_or_set("report", expensive_factory),
            manager.get_or_set("report", expensive_factory),
            manager.get_or_set("report", expensive_factory),
        )

        assert list(results) == [{"status": "ok"}, {"status": "ok"}, {"status": "ok"}]
        assert calls == 1
        assert await manager.get("report") == {"status": "ok"}


@pytest.mark.parametrize("backend_name", _STAMPEDE_BACKEND_PARAMS)
async def test_stampede_protection_crashed_winner_across_backends(
    backend_name: str,
) -> None:
    """When a winner crashes, waiters wait for lock expiry and take over across backends."""
    async with _stampede_backend_context(backend_name) as backend:
        manager = CacheManager(backend=backend, lock=True, lock_ttl=1)
        calls = 0

        async def factory() -> str:
            nonlocal calls
            calls += 1
            return "recovered"

        # Simulate crashed winner holding the lock for 1 second
        crashed_lock = CacheLock(
            name=manager._cache_key("crashed_key"), ttl=1, backend=backend
        )
        assert await crashed_lock.acquire(blocking=False) is True

        results = await asyncio.wait_for(
            asyncio.gather(
                *(manager.get_or_set("crashed_key", factory) for _ in range(5))
            ),
            timeout=10,
        )
        assert list(results) == ["recovered"] * 5
        assert calls == 1
        assert await manager.get("crashed_key") == "recovered"


@pytest.mark.parametrize("backend_name", _STAMPEDE_BACKEND_PARAMS)
async def test_stampede_protection_raising_factory_across_backends(
    backend_name: str,
) -> None:
    """If factory raises, lock is released cleanly and subsequent callers can compute across backends."""
    async with _stampede_backend_context(backend_name) as backend:
        manager = CacheManager(backend=backend, lock=True)

        def failing_factory() -> None:
            msg = "database error"
            raise ValueError(msg)

        with pytest.raises(ValueError, match="database error"):
            await manager.get_or_set("fail_key", failing_factory)

        # Lock is released and key is not cached
        lock = CacheLock(name=manager._cache_key("fail_key"), backend=backend)
        assert await lock.locked() is False
        assert await manager.get("fail_key") is None

        # Subsequent caller can compute and store normally
        result = await manager.get_or_set("fail_key", lambda: "recovered")
        assert result == "recovered"
        assert await manager.get("fail_key") == "recovered"


@pytest.mark.parametrize("backend_name", _STAMPEDE_BACKEND_PARAMS)
async def test_stampede_protection_wait_timeout_across_backends(
    backend_name: str,
) -> None:
    """Wait timeout raises LockTimeoutError or falls back to factory across backends."""
    async with _stampede_backend_context(backend_name) as backend:
        manager = CacheManager(backend=backend, lock=True)

        # Hold lock with longer TTL
        lock = CacheLock(
            name=manager._cache_key("timeout_key"), ttl=10, backend=backend
        )
        assert await lock.acquire(blocking=False) is True

        try:
            # 1. raise_on_timeout=True raises LockTimeoutError
            with pytest.raises(LockTimeoutError) as exc_info:
                await manager.get_or_set(
                    "timeout_key",
                    lambda: "value",
                    wait_timeout=0.05,
                    raise_on_timeout=True,
                )
            assert isinstance(exc_info.value, TimeoutError)

            # 2. raise_on_timeout=False falls back to factory
            result = await manager.get_or_set(
                "timeout_key",
                lambda: "fallback_value",
                wait_timeout=0.05,
                raise_on_timeout=False,
            )
            assert result == "fallback_value"
        finally:
            await lock.release()


async def test_stampede_protection_waiter_takes_over_lock(
    memory_backend: MemoryBackend,
) -> None:
    """A waiter acquires the lock on a later tick when the previous lock is released."""
    manager = CacheManager(backend=memory_backend)
    calls = 0

    lock = CacheLock(
        name=manager._cache_key("takeover"), ttl=10, backend=memory_backend
    )
    assert await lock.acquire(blocking=False) is True

    async def release_soon() -> None:
        await asyncio.sleep(0.06)
        await lock.release()

    async def factory() -> str:
        nonlocal calls
        calls += 1
        return "taken_over"

    task = asyncio.create_task(release_soon())
    result = await manager.get_or_set("takeover", factory, lock=True, wait_timeout=1.0)
    await task
    assert result == "taken_over"
    assert calls == 1


async def test_stampede_protection_value_found_on_timeout_check(
    memory_backend: MemoryBackend,
) -> None:
    """If the value appears just as wait_timeout elapses, it returns the cached value."""
    manager = CacheManager(backend=memory_backend)

    lock = CacheLock(
        name=manager._cache_key("late_val"), ttl=10, backend=memory_backend
    )
    assert await lock.acquire(blocking=False) is True

    async def populate_late() -> None:
        await asyncio.sleep(0.06)
        await manager.set("late_val", "late_result")
        await lock.release()

    task = asyncio.create_task(populate_late())
    result = await manager.get_or_set(
        "late_val",
        lambda: "should_not_run",
        lock=True,
        wait_timeout=0.08,
        raise_on_timeout=True,
    )
    await task
    assert result == "late_result"


async def test_stampede_protection_winner_rechecks_inside_execution(
    memory_backend: MemoryBackend,
) -> None:
    """If value appears after lock acquisition check, _execute_as_winner returns cached value."""
    import unittest.mock

    manager = CacheManager(backend=memory_backend)
    first_get = True

    async def sneaky_get(_key: str, default: Any = None) -> Any:
        nonlocal first_get
        if first_get:
            first_get = False
            return default
        return "sneaky_cached"

    with unittest.mock.patch.object(manager, "get", side_effect=sneaky_get):
        result = await manager.get_or_set("sneaky", lambda: "from_factory", lock=True)
        assert result == "sneaky_cached"


# --- Lock default (#280) --------------------------------------------------------


async def test_get_or_set_uses_the_lock_by_default_without_warning(
    memory_backend: MemoryBackend,
) -> None:
    """The 0.3.9 notice is gone: relying on the default is silent."""
    manager = CacheManager(backend=memory_backend)

    # filterwarnings = ["error"] turns a leftover FutureWarning into a failure.

    assert await manager.get_or_set("a", lambda: 1) == 1
    assert manager.lock is True


@pytest.mark.parametrize("lock", [False, True])
async def test_get_or_set_keeps_an_explicit_manager_lock(
    memory_backend: MemoryBackend, lock: bool
) -> None:
    """An explicit manager setting decides for calls that pass no ``lock=``."""
    manager = CacheManager(backend=memory_backend, lock=lock)
    calls = 0

    async def factory() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return 1

    results = await asyncio.gather(
        manager.get_or_set("a", factory),
        manager.get_or_set("a", factory),
    )

    assert list(results) == [1, 1]
    assert calls == (1 if lock else 2)


# --- pydantic values, typed reads and counters (#249) ---------------------------


class _User(BaseModel):
    id: int
    joined: datetime
    tags: frozenset[str] = frozenset()


_ALICE = _User(id=1, joined=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))


async def test_values_pydantic_can_write_are_stored_as_their_json_form(
    cache_manager: CacheManager,
) -> None:
    """A model, a datetime, a Decimal, a UUID and a set no longer raise."""
    await cache_manager.set(
        "mixed",
        {
            "user": _ALICE,
            "price": Decimal("1.50"),
            "id": UUID(int=1),
            "seen": {1},
        },
    )

    assert await cache_manager.get("mixed") == {
        "user": {"id": 1, "joined": "2026-01-02T03:04:05Z", "tags": []},
        "price": "1.50",
        "id": "00000000-0000-0000-0000-000000000001",
        "seen": [1],
    }


async def test_get_with_a_type_returns_the_typed_value(
    cache_manager: CacheManager,
) -> None:
    await cache_manager.set("user:1", _ALICE)
    await cache_manager.set("users", [_ALICE, _ALICE])
    await cache_manager.set("when", _ALICE.joined)

    assert await cache_manager.get("user:1", type_=_User) == _ALICE
    assert await cache_manager.get("users", type_=list[_User]) == [_ALICE, _ALICE]
    assert await cache_manager.get("when", type_=datetime) == _ALICE.joined
    # Without a type the JSON form comes back, as before.
    assert isinstance(await cache_manager.get("user:1"), dict)
    assert await cache_manager.get("missing", "fallback", type_=_User) == "fallback"


async def test_a_stored_value_that_does_not_fit_the_type_is_a_miss(
    cache_manager: CacheManager, caplog: pytest.LogCaptureFixture
) -> None:
    """Written before a field was added, say: the default, and a digest in the log."""
    await cache_manager.set("user:alice@example.com", {"id": 1})

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"):
        value = await cache_manager.get(
            "user:alice@example.com", "fallback", type_=_User
        )

    assert value == "fallback"
    assert log_ref("user:alice@example.com") in caplog.text
    assert "alice@example.com" not in caplog.text


async def test_get_or_set_with_a_type_is_typed_on_a_miss_and_on_a_hit(
    cache_manager: CacheManager,
) -> None:
    calls = 0

    def factory() -> _User:
        nonlocal calls
        calls += 1
        return _ALICE

    first = await cache_manager.get_or_set("user:1", factory, type_=_User)
    second = await cache_manager.get_or_set("user:1", factory, type_=_User)

    assert first == second == _ALICE
    assert calls == 1


@pytest.mark.parametrize("lock", [True, False])
async def test_get_or_set_recomputes_a_value_that_does_not_fit_the_type(
    cache_manager: CacheManager, lock: bool
) -> None:
    await cache_manager.set("user:1", {"id": 1})

    value = await cache_manager.get_or_set(
        "user:1", lambda: _ALICE, type_=_User, lock=lock
    )

    assert value == _ALICE
    assert await cache_manager.get("user:1", type_=_User) == _ALICE


async def test_get_or_set_raises_when_the_factory_value_does_not_fit_the_type(
    cache_manager: CacheManager,
) -> None:
    with pytest.raises(ValidationError):
        await cache_manager.get_or_set("user:1", lambda: {"id": 1}, type_=_User)


async def test_a_get_override_without_type_still_serves_get_or_set(
    memory_backend: MemoryBackend,
) -> None:
    """A subclass written before `type_` existed keeps working."""

    class Mine(CacheManager):
        async def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
            return await super().get(key, default)

    manager = Mine(backend=memory_backend)

    assert await manager.get_or_set("k", lambda: 1) == 1
    assert await manager.get_or_set("k", lambda: 2) == 1


async def test_increment_counts_under_the_managers_prefix(
    cache_manager: CacheManager,
) -> None:
    assert await cache_manager.increment("hits") == 1
    assert await cache_manager.increment("hits", 4) == 5
    assert await cache_manager.increment("hits", -2) == 3

    # Readable and removable like any other value of this manager.
    assert await cache_manager.get("hits") == 3
    assert await cache_manager.has("hits") is True
    key = f"{cache_manager.key_prefix}hits"
    assert await cache_manager.backend.get(key) is not None
    assert await cache_manager.delete("hits") is True
    assert await cache_manager.increment("hits") == 1


async def test_increment_applies_the_ttl_or_the_default_ttl(
    memory_backend: MemoryBackend,
) -> None:
    manager = CacheManager(backend=memory_backend, default_ttl=30)

    await manager.increment("a")
    await manager.increment("b", ttl=timedelta(minutes=5))

    now = time.time()
    a, b = (
        memory_backend.cache["cache:a"].expiry,
        memory_backend.cache["cache:b"].expiry,
    )
    assert a is not None
    assert b is not None
    assert 25 < a - now <= 30
    assert 295 < b - now <= 300


async def test_increment_refuses_a_key_that_holds_another_value(
    cache_manager: CacheManager,
) -> None:
    await cache_manager.set("name", "alice")

    with pytest.raises(CacheXError):
        await cache_manager.increment("name")
    with pytest.raises(TypeError):
        await cache_manager.increment("n", 1.5)  # type: ignore[arg-type]


async def test_a_type_that_cannot_be_hashed_is_still_accepted(
    memory_backend: MemoryBackend,
) -> None:
    """The adapters are kept in a cache keyed on the type; this one cannot be a key."""
    manager = CacheManager(backend=memory_backend)
    unhashable = Annotated[int, ["metadata"]]
    await manager.set("n", "3")

    assert await manager.get("n", type_=unhashable) == 3


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b"raw", id="bytes"),
        pytest.param(b"\xff\xfe", id="bytes-not-utf8"),
        pytest.param(bytearray(b"raw"), id="bytearray"),
        pytest.param(SecretStr("hunter2"), id="secret"),
        pytest.param(object(), id="object"),
    ],
)
async def test_values_pydantic_would_not_write_faithfully_are_refused(
    cache_manager: CacheManager, value: object
) -> None:
    """Bytes would come back as text and a secret as its mask: still a TypeError."""
    with pytest.raises(TypeError, match="not JSON serializable"):
        await cache_manager.set("k", {"nested": value})

    assert await cache_manager.has("k") is False


async def test_an_iterator_is_refused_and_not_consumed(
    cache_manager: CacheManager,
) -> None:
    numbers = (n for n in range(3))

    with pytest.raises(TypeError):
        await cache_manager.set("k", numbers)

    assert list(numbers) == [0, 1, 2]


async def test_a_stored_none_needs_a_type_that_allows_it(
    cache_manager: CacheManager,
) -> None:
    await cache_manager.set("user:0", None)

    assert await cache_manager.get("user:0", "fallback", type_=_User) == "fallback"
    assert await cache_manager.get("user:0", "fallback", type_=_User | None) is None


class _Credentials(BaseModel):
    user: str
    password: SecretStr


class _Account(BaseModel):
    logins: list[_Credentials]


@dataclasses.dataclass
class _Token:
    value: SecretStr


_HUNTER = _Credentials(user="a", password=SecretStr("hunter2"))


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(_HUNTER, id="model"),
        pytest.param(_Account(logins=[_HUNTER]), id="nested-model"),
        pytest.param(_Token(value=SecretStr("t")), id="dataclass"),
        pytest.param({"accounts": [_HUNTER]}, id="model-in-a-dict"),
    ],
)
async def test_a_model_with_a_secret_field_is_refused(
    cache_manager: CacheManager, value: object
) -> None:
    """Stored as its mask, a typed read would return "**********" as the secret."""
    with pytest.raises(TypeError, match="would be stored as its mask") as excinfo:
        await cache_manager.set("k", value)

    assert "hunter2" not in str(excinfo.value)
    assert await cache_manager.has("k") is False
    with pytest.raises(TypeError, match="would be stored as its mask"):
        await cache_manager.get_or_set("k", lambda: value)


class _Tokens(BaseModel):
    values: Iterable[SecretStr]


class _RawTokens(BaseModel):
    values: Iterable[SecretBytes]


class _Numbers(BaseModel):
    values: Iterable[int]


class _ReadNumbers(BaseModel):
    values: Iterable[int]

    @field_serializer("values")
    def _all(self, values: Iterable[int]) -> list[int]:
        return list(values)


class _Shown(Secret[str]):
    """Its JSON form is not the usual mask."""

    def _display(self) -> str:
        return "****" + self.get_secret_value()[-2:]


class _ReadShown(BaseModel):
    values: Iterable[_Shown]

    @field_serializer("values")
    def _all(self, values: Iterable[_Shown]) -> list[_Shown]:
        return list(values)


class _FirstAndSecret(BaseModel):
    values: Iterable[int]
    token: _Shown

    @field_serializer("values")
    def _first(self, values: Iterable[int]) -> int:
        return next(iter(values))


@dataclasses.dataclass(frozen=True)
class _Credential:
    token: object
    scopes: Iterable[object] = ()


class _Tag(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str


class _Tagged(BaseModel):
    """pydantic cannot dump it in python mode: a dict has no hash."""

    tags: set[_Tag]
    values: Iterable[object] = ()


class _TaggedRows(BaseModel):
    rows: Iterable[_Tagged]


class _Queue(BaseModel):
    values: deque[Iterable[SecretStr]]


class _Falsy(BaseModel):
    values: Iterable[Secret[int]]


class _Groups(BaseModel):
    groups: Iterable[Iterable[SecretStr]]


class _Extra(BaseModel):
    model_config = ConfigDict(extra="allow")

    values: Iterable[int] = ()


class _TokenRows(BaseModel):
    rows: Iterable[_Tokens]


class _Counted(BaseModel):
    values: Iterable[SecretStr]

    @field_serializer("values")
    def _count(self, values: Iterable[SecretStr]) -> int:
        return len(list(values))


class _CountsBeside(BaseModel):
    values: Iterable[SecretStr]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def count(self) -> int:
        return len(list(self.values))


class _Pages(Iterator[int]):
    """An iterator that is more than its items."""

    total = 7

    def __next__(self) -> int:
        raise AssertionError  # nothing asks for a page


class _Labelled(BaseModel):
    """Its serializer does not run for the search, which gets the iterator."""

    pages: Any
    numbers: Iterable[int] = ()

    @field_serializer("pages", when_used="json")
    def _type(self, pages: _Pages) -> str:
        return type(pages).__name__


class _Report(BaseModel):
    pages: Any
    numbers: Iterable[int] = ()

    @field_serializer("pages")
    def _type(self, pages: _Pages) -> str:
        return type(pages).__name__

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total(self) -> int:
        return int(self.pages.total)


class _Upload(BaseModel):
    body: Any
    password: SecretStr

    @field_serializer("body")
    def _text(self, body: BytesIO) -> str:
        body.seek(0)
        return body.read().decode()


class _Mixed(BaseModel):
    values: Iterable[str]
    note: str


class _NumbersAndSecret(BaseModel):
    values: Iterable[int]
    token: SecretStr


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(lambda: _Tokens(values=[SecretStr("hunter2")]), id="str"),
        pytest.param(lambda: _RawTokens(values=[SecretBytes(b"hunter2")]), id="bytes"),
        pytest.param(
            lambda: {"rows": [_Tokens(values=[SecretStr(""), SecretStr("hunter2")])]},
            id="nested",
        ),
        pytest.param(
            # An empty secret elsewhere is still found by its type.
            lambda: _NumbersAndSecret(values=[1], token=SecretStr("")),
            id="beside-the-iterable",
        ),
        pytest.param(
            lambda: _ReadShown(values=[_Shown("hunter2")]), id="read-by-a-serializer"
        ),
        pytest.param(
            lambda: _FirstAndSecret(values=[1], token=_Shown("hunter2")),
            id="beside-one-a-serializer-reads",
        ),
        pytest.param(lambda: {_Credential(SecretStr("hunter2"))}, id="set"),
        pytest.param(
            lambda: {"a": frozenset({_Credential(SecretStr("hunter2"))})},
            id="frozenset",
        ),
        pytest.param(
            lambda: {_Credential("", (SecretStr(n) for n in ("hunter2",)))},
            id="iterator-in-a-set-member",
        ),
        pytest.param(
            lambda: _Queue(values=deque([[SecretStr("hunter2")]])), id="deque"
        ),
        pytest.param(lambda: _Falsy(values=[Secret[int](0)]), id="falsy"),
        pytest.param(
            lambda: _Upload(body=BytesIO(b"abc"), password=SecretStr("hunter2")),
            id="beside-a-file",
        ),
        pytest.param(
            lambda: _CountsBeside(values=[SecretStr("hunter2")]),
            id="read-by-a-computed-field-too",
        ),
        pytest.param(
            lambda: _Groups(groups=[[SecretStr("hunter2")]]), id="iterable-of-iterables"
        ),
        pytest.param(
            lambda: _TokenRows(rows=[_Tokens(values=[SecretStr("hunter2")])]),
            id="iterable-of-models",
        ),
        pytest.param(
            lambda: _Extra(more=(each for each in [SecretStr("hunter2")])),
            id="extra-field",
        ),
    ],
)
async def test_a_secret_in_an_iterable_field_is_refused(
    cache_manager: CacheManager, value: Callable[[], object]
) -> None:
    """It was stored as "**********" (#677).

    pydantic 2.7 cannot write some of them, which is refused as well.
    """
    with pytest.raises(TypeError, match="not JSON serializable") as excinfo:
        await cache_manager.set("k", value())

    assert "hunter2" not in str(excinfo.value)
    assert await cache_manager.has("k") is False


@pytest.mark.parametrize("kind", [_Numbers, _ReadNumbers])
async def test_an_iterable_field_without_a_secret_is_stored(
    cache_manager: CacheManager, kind: type[_Numbers | _ReadNumbers]
) -> None:
    """The search for a secret must not read it before the encoder: a field
    serializer then wrote an empty list (#677)."""
    model = kind(values=[1, 2])
    await cache_manager.set("k", model)

    assert await cache_manager.get("k") == {"values": [1, 2]}
    assert list(model.values) == [1, 2]  # not used up


async def test_an_iterator_of_a_class_of_its_own_is_left_in_place(
    cache_manager: CacheManager,
) -> None:
    """A serializer may want more of it than its items (a file's name)."""
    pages = _Pages()
    report = _Report(pages=pages)
    await cache_manager.set("k", report)

    assert await cache_manager.get("k") == {
        "pages": "_Pages",
        "numbers": [],
        "total": 7,
    }
    assert report.pages is pages

    await cache_manager.set("k", _Labelled(pages=pages))
    assert await cache_manager.get("k") == {"pages": "_Pages", "numbers": []}


async def test_one_model_can_be_stored_again_and_again(
    cache_manager: CacheManager,
) -> None:
    """Each time the stand-in was wrapped in another one."""
    model = _Numbers(values=[1, 2])
    for _ in range(3):
        await cache_manager.set("k", model)
    first = vars(model)["values"]
    await cache_manager.set("k", model)

    assert await cache_manager.get("k") == {"values": [1, 2]}
    assert vars(model)["values"] is first
    assert not isinstance(first.source, type(first))
    assert next(iter(model.values)) == 1
    await cache_manager.set("k", model)  # only what is left
    assert await cache_manager.get("k") == {"values": [2]}
    assert list(model.values) == [2]


class _Child(BaseModel):
    values: Iterable[int]
    parent: "_Child | None" = None
    children: list["_Child"] = []

    @field_serializer("parent")
    def _id(self, parent: object) -> int:
        return 0


async def test_what_rows_with_a_set_of_models_share_is_walked_once(
    cache_manager: CacheManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also where they refer back to it, which must not go on forever."""
    from fastapi_cachex import manager as module

    walked: list[object] = []
    written = module._written_fields

    def counting(value: object) -> list[object]:
        walked.append(value)
        return written(value)

    class Row(_Tagged):
        parent: Any

        @field_serializer("parent")
        def _id(self, parent: object) -> int:
            return 0

    monkeypatch.setattr(module, "_written_fields", counting)
    rows: list[Row] = []
    rows += [Row(tags={_Tag(name="a")}, parent=_AnyValue(value=rows)) for _ in range(9)]
    for row in rows:
        row.parent.value = rows
    await cache_manager.set("k", rows)

    assert len(await cache_manager.get("k")) == len(rows)
    assert len(walked) < 5 * len(rows)


async def test_what_rows_share_is_walked_once(
    cache_manager: CacheManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each row walked its parent, and so all its siblings."""
    from fastapi_cachex import manager as module

    walked: list[object] = []
    slots = module._slots

    def counting(item: object) -> tuple[Any, list[tuple[Any, Any]]]:
        walked.append(item)
        return slots(item)

    monkeypatch.setattr(module, "_slots", counting)
    parent = _Child(values=[])
    parent.children = [_Child(values=[n], parent=parent) for n in range(100)]
    await cache_manager.set("k", parent.children)

    assert (await cache_manager.get("k"))[99]["values"] == [99]
    assert len(walked) < 500


class _Remembers(BaseModel):
    """Reads its iterator once and keeps the result."""

    values: Iterable[int]

    @computed_field  # type: ignore[prop-decorator]
    @functools.cached_property
    def total(self) -> int:
        return sum(self.values)


async def test_what_a_model_remembers_is_computed_from_its_items(
    cache_manager: CacheManager,
) -> None:
    model = _Remembers(values=[1, 2])
    await cache_manager.set("k", {"nested": model})

    assert await cache_manager.get("k") == {"nested": {"values": [1, 2], "total": 3}}
    assert model.total == 3


class _SecretTag(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: SecretStr


class _TaggedSecret(_Tagged):
    """What its parent does not declare is not written for a field of that type."""

    token: SecretStr


class _TaggedBytes(_Tagged):
    token: SecretBytes


class _AnyValue(BaseModel):
    value: Any


class _TaggedAny(_Tagged):
    value: Any


class _SecretChoice(enum.Enum):
    ONE = SecretStr("hunter2")


class _ComputedSecret(_Tagged):
    @computed_field  # type: ignore[prop-decorator]
    @property
    def token(self) -> SecretStr:
        return SecretStr("hunter2")


class _HiddenSecret(_TaggedSecret):
    @field_serializer("token")
    def _length(self, token: SecretStr) -> int:
        return len(token.get_secret_value())


_TAGS = {_Tag(name="a")}


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(
            lambda: _TaggedSecret(tags=_TAGS, token=SecretStr("hunter2")), id="field"
        ),
        pytest.param(
            lambda: [{"a": _TaggedSecret(tags=_TAGS, token=SecretStr("hunter2"))}],
            id="nested",
        ),
        pytest.param(
            lambda: _Tagged(tags=_TAGS, values=[SecretStr("hunter2")]), id="iterable"
        ),
        pytest.param(
            lambda: _TaggedBytes(tags=_TAGS, token=SecretBytes(b"hunter2")), id="bytes"
        ),
        pytest.param(
            lambda: _TaggedAny(tags=_TAGS, value=_SecretChoice.ONE), id="enum"
        ),
        pytest.param(
            lambda: _TaggedRows(
                rows=[_Tagged(tags=_TAGS, values=[SecretStr("hunter2")])]
            ),
            id="iterable-of-models",
        ),
        pytest.param(
            lambda: _Tagged(
                tags=_TAGS, values=[{SecretStr("hunter2"): [_Falsy.__name__]}]
            ),
            id="dict-key",
        ),
        pytest.param(lambda: _ComputedSecret(tags=_TAGS), id="computed-field"),
        pytest.param(
            lambda: RootModel[set[_SecretTag]]({_SecretTag(name=SecretStr("hunter2"))}),
            id="in-the-set",
        ),
    ],
)
async def test_a_secret_beside_a_set_of_models_is_refused(
    cache_manager: CacheManager, value: Callable[[], object]
) -> None:
    """The whole model went unsearched, and the secret was stored as its mask (#730).

    pydantic 2.7 cannot write some of them, which is refused as well.
    """
    with pytest.raises(TypeError, match="not JSON serializable"):
        await cache_manager.set("k", value())


async def test_a_secret_that_is_not_written_beside_a_set_of_models_is_no_obstacle(
    cache_manager: CacheManager,
) -> None:
    rows = _TaggedRows(rows=[_TaggedSecret(tags=_TAGS, token=SecretStr("hunter2"))])
    await cache_manager.set("k", rows)
    assert await cache_manager.get("k") == {
        "rows": [{"tags": [{"name": "a"}], "values": []}]
    }

    # An empty secret has no mask to look for, only "".
    rows = _TaggedRows(rows=[_TaggedSecret(tags=_TAGS, token=SecretStr(""))])
    await cache_manager.set(
        "k", _TaggedAny(tags=_TAGS, value={"note": "", "rows": rows})
    )

    mask = "*" * 10  # text, not the mask of a secret
    await cache_manager.set("k", _Tagged(tags=_TAGS, values=[mask]))
    assert await cache_manager.get("k") == {"tags": [{"name": "a"}], "values": [mask]}

    hidden = _HiddenSecret(tags=_TAGS, token=SecretStr("hunter2"))
    await cache_manager.set("k", hidden)
    assert (await cache_manager.get("k"))["token"] == 7


async def test_a_set_of_models_is_no_obstacle(cache_manager: CacheManager) -> None:
    row = {"tags": [{"name": "a"}], "values": [1]}
    tagged = [_Tagged(tags={_Tag(name="a")}, values=[1]) for _ in range(3)]
    await cache_manager.set(
        "k", {"one": tagged[0], "all": _TaggedRows(rows=tagged[1:])}
    )

    assert await cache_manager.get("k") == {"one": row, "all": {"rows": [row, row]}}


async def test_what_a_failing_serializer_read_is_put_back(
    cache_manager: CacheManager,
) -> None:
    class Fails(BaseModel):
        values: Iterable[int]

        @field_serializer("values")
        def _fail(self, values: Iterable[int]) -> int:
            next(iter(values))
            raise ValueError

    model = Fails(values=[1, 2])
    with pytest.raises(TypeError):
        await cache_manager.set("k", model)
    assert list(model.values) == [1, 2]


async def test_an_endless_iterator_is_read_no_further_than_the_encoder_does(
    cache_manager: CacheManager,
) -> None:
    class First(BaseModel):
        values: Iterable[int]

        @field_serializer("values", when_used="json")
        def _first(self, values: Iterable[int]) -> list[int]:
            return list(itertools.islice(values, 2))

    model = First(values=itertools.count())
    await cache_manager.set("k", model)

    assert await cache_manager.get("k") == {"values": [0, 1]}
    assert list(itertools.islice(model.values, 3)) == [0, 1, 2]


async def test_a_set_may_mix_dataclasses_with_other_values(
    cache_manager: CacheManager,
) -> None:
    class Name(str):
        """pydantic has no schema for it, but writes it."""

        __slots__ = ()

    await cache_manager.set("k", {_Credential("a"), Name("b")})
    stored = await cache_manager.get("k")
    assert sorted(stored, key=str) == ["b", {"token": "a", "scopes": []}]


async def test_a_stored_dataclass_keeps_its_hash(cache_manager: CacheManager) -> None:
    credential = _Credential("a", (n for n in (1, 2)))
    known = {credential}
    twin = dataclasses.replace(credential)
    await cache_manager.set("k", credential)

    assert await cache_manager.get("k") == {"token": "a", "scopes": [1, 2]}
    assert credential in known
    assert credential == twin


async def test_a_failed_store_keeps_the_items(cache_manager: CacheManager) -> None:
    model = _Numbers(values=[1, 2])
    await cache_manager.set("k", [model, model])
    assert await cache_manager.get("k") == [{"values": [1, 2]}] * 2
    with pytest.raises(TypeError):
        await cache_manager.set("k", [model, object()])

    assert list(model.values) == [1, 2]


async def test_what_a_serializer_leaves_unread_is_not_lost(
    cache_manager: CacheManager,
) -> None:
    class First(BaseModel):
        values: Iterable[int]

        @field_serializer("values")
        def _first(self, values: Iterable[int]) -> int:
            return next(iter(values))

    model = First(values=[1, 2, 3])
    await cache_manager.set("k", model)

    assert await cache_manager.get("k") == {"values": 1}
    assert list(model.values) == [1, 2, 3]


async def test_a_failed_encoding_leaves_no_shortened_iterator(
    cache_manager: CacheManager,
) -> None:
    """What was read is gone, as before: it must not look like the whole."""

    def numbers() -> Iterator[int]:
        yield 1
        raise RuntimeError

    model = _Numbers(values=numbers())
    with pytest.raises((RuntimeError, TypeError)):
        await cache_manager.set("k", model)
    with pytest.raises(RuntimeError):
        list(model.values)


async def test_only_a_secret_that_is_written_counts(
    cache_manager: CacheManager,
) -> None:
    """Text that looks like a mask is no secret, nor is one a serializer drops."""
    mask = "*" * 10
    await cache_manager.set("k", _Mixed(values=[mask], note=mask))
    assert await cache_manager.get("k") == {"values": [mask], "note": mask}

    await cache_manager.set("k", _Counted(values=[SecretStr("a"), SecretStr("b")]))
    assert await cache_manager.get("k") == {"values": 2}


async def test_a_model_without_its_secret_field_is_stored(
    cache_manager: CacheManager,
) -> None:
    class Public(BaseModel):
        user: str
        password: SecretStr = Field(exclude=True)

    await cache_manager.set("a", Public(user="a", password=SecretStr("hunter2")))
    await cache_manager.set("b", _HUNTER.model_dump(mode="json", exclude={"password"}))

    assert await cache_manager.get("a") == {"user": "a"}
    assert await cache_manager.get("b") == {"user": "a"}


class _StrictVisit(BaseModel, strict=True):
    at: datetime
    seat: tuple[int, int]


async def test_a_strict_model_is_read_back_from_its_json(
    cache_manager: CacheManager,
) -> None:
    """Validated as JSON: in Python mode strict refuses the str and the list."""
    visit = _StrictVisit(at=_ALICE.joined, seat=(1, 2))

    made = await cache_manager.get_or_set("visit", lambda: visit, type_=_StrictVisit)

    assert made == visit
    assert await cache_manager.get("visit", type_=_StrictVisit) == visit


# --- get_many / set_many (#249) ----------------------------------------------


async def test_set_many_then_get_many_round_trips(cache_manager: CacheManager) -> None:
    await cache_manager.set_many({"a": {"n": 1}, "b": [1, 2], "none": None})

    found = await cache_manager.get_many(["a", "b", "none", "missing", "a"])

    # A stored None is there; a miss is not.
    assert found == {"a": {"n": 1}, "b": [1, 2], "none": None}
    # The same keys and encoding as set() and get().
    assert await cache_manager.get("a") == {"n": 1}
    await cache_manager.set("c", "single")
    assert await cache_manager.get_many(["c"]) == {"c": "single"}
    assert await cache_manager.backend.get("cache:a") is not None


async def test_get_many_and_set_many_take_nothing(cache_manager: CacheManager) -> None:
    await cache_manager.set_many({})

    assert await cache_manager.get_many([]) == {}


async def test_batches_are_one_backend_call_each(
    memory_backend: MemoryBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = CacheManager(backend=memory_backend)

    async def one_at_a_time(*args: Any, **kwargs: Any) -> None:
        msg = "a batch went to the backend one key at a time"
        raise AssertionError(msg)

    monkeypatch.setattr(memory_backend, "get", one_at_a_time)
    monkeypatch.setattr(memory_backend, "set", one_at_a_time)

    await manager.set_many({"a": 1, "b": 2})

    assert await manager.get_many(["a", "b"]) == {"a": 1, "b": 2}


async def test_get_many_with_a_type_returns_typed_values(
    cache_manager: CacheManager, caplog: pytest.LogCaptureFixture
) -> None:
    """A value that does not fit is a miss, as for get(): left out, a digest logged."""
    await cache_manager.set_many(
        {"user:1": _ALICE, "user:alice@example.com": {"id": 1}, "user:0": None}
    )
    keys = ["user:1", "user:alice@example.com", "user:0"]

    with caplog.at_level(logging.WARNING, logger="fastapi_cachex.manager"):
        found = await cache_manager.get_many(keys, type_=_User)

    assert found == {"user:1": _ALICE}
    assert log_ref("user:alice@example.com") in caplog.text
    assert "alice@example.com" not in caplog.text
    assert await cache_manager.get_many(keys, type_=_User | None) == {
        "user:1": _ALICE,
        "user:0": None,
    }


async def test_get_many_leaves_out_content_it_cannot_decode(
    memory_backend: MemoryBackend,
) -> None:
    manager = CacheManager(backend=memory_backend)
    await manager.set("good", 1)
    await memory_backend.set("cache:bad", CacheEntry(fingerprint="x", content=b"{"))

    assert await manager.get_many(["bad", "good"]) == {"good": 1}


async def test_set_many_with_a_value_it_cannot_encode_stores_nothing(
    cache_manager: CacheManager,
) -> None:
    with pytest.raises(TypeError):
        await cache_manager.set_many({"fine": 1, "broken": object()})

    assert await cache_manager.get_many(["fine", "broken"]) == {}


async def test_set_many_uses_the_ttl_or_the_default_ttl(
    memory_backend: MemoryBackend, clock: Clock
) -> None:
    manager = CacheManager(backend=memory_backend, default_ttl=10)
    await manager.set_many({"default": 1})
    await manager.set_many({"explicit": 2}, ttl=timedelta(seconds=100))

    clock.advance(11)

    assert await manager.get_many(["default", "explicit"]) == {"explicit": 2}


@pytest.mark.parametrize("keys", ["user:1", b"user:1"])
async def test_get_many_refuses_a_single_key(
    cache_manager: CacheManager, keys: Any
) -> None:
    """It would be read as one key per character."""
    with pytest.raises(TypeError, match="iterable of keys, not a single str"):
        await cache_manager.get_many(keys)
