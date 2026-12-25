# Distributed Lock

`CacheLock` is a distributed lock built on backend atomic primitives (`set_if_absent`, `delete_if_equals`, `expire_if_equals`). While a holder keeps its lock within the lock's `ttl`, no other process or container sharing the same cache backend can acquire it. The lock is a lease, not a fencing lock: a holder that runs past the `ttl` without renewing loses it, and another caller may acquire it while the first is still working (see **TTL Expiration** below).

```python
from fastapi import HTTPException
from fastapi_cachex import CacheLock, LockTimeoutError

# Usage as an async context manager:
async with CacheLock(f"report:{report_id}", ttl=30):
    ...  # one holder at a time, as long as the work fits in the ttl

# Explicit acquire and release calls. blocking, timeout and poll_interval are
# constructor arguments; acquire() can override each one per call. ttl also
# takes a timedelta.
lock = CacheLock(f"stream:{user_id}", ttl=60, blocking=False)
if not await lock.acquire():
    raise HTTPException(409, detail="Lock already held")
try:
    ...
    await lock.extend(60)  # long-running tasks renew before expiry
finally:
    await lock.release()

# Wait up to 5 seconds, checking every 100 ms, then give up:
lock = CacheLock(f"report:{report_id}", ttl=30, timeout=5, poll_interval=0.1)
if not await lock.acquire():
    raise HTTPException(503, detail="Try again later")

# Work of unknown length: renew in the background until the block ends.
async with CacheLock(f"export:{user_id}", ttl=30, auto_extend=True) as lock:
    await build_export()
if lock.lost:
    ...  # exclusion was broken at some point: check or redo the result
```

Complete runnable example: [`examples/cache_lock.py`](https://github.com/allen0099/FastAPI-CacheX/blob/master/examples/cache_lock.py).

## Behavior

- **Safety & Token Ownership**: Each `CacheLock` instance generates a unique token (`secrets.token_hex(16)`) stored inside a `CacheEntry`. Releases (`release()`) and extensions (`extend()`) use owner-checked backend primitives (`delete_if_equals` and `expire_if_equals`), so a holder whose lock expired cannot release or renew a lock claimed by someone else.
- **Blocking & Non-blocking Modes**:
    - Non-blocking (`acquire(blocking=False)`): Performs a single atomic `set_if_absent` and immediately returns `True` if acquired or `False` if held.
    - Blocking (the default; `CacheLock(..., blocking=True, timeout=None, poll_interval=0.1)`, each overridable per `acquire()` call, where `None` means "use the instance's value"): Retries at `poll_interval` seconds until acquired or until `timeout` seconds elapse. The default `timeout=None` makes a blocking `acquire()` (and `async with CacheLock(...)`) wait indefinitely until the lock becomes free. If a finite `timeout` is reached, `acquire()` returns `False`. `poll_interval` must be a positive, finite number and `timeout` `None` or a number other than NaN (`0` or a negative number tries once); anything else raises `ValueError` or `TypeError`, in the constructor or in `acquire()`. Earlier versions accepted `poll_interval=0`, which made a waiting `acquire()` call the backend in a tight loop (#578).
- **Interrupted Acquisition**: If `acquire()` is cancelled (a request timeout, a client disconnect) or fails while its `set_if_absent` is in flight, the backend may already have stored the claim. `acquire()` then deletes it with `delete_if_equals` before re-raising, so the lock does not stay held by nobody until its `ttl` runs out (before 0.4.1 it did). The delete is shielded from a second cancellation and is best effort: if it fails, a `WARNING` is logged on the `fastapi_cachex.lock` logger (at most once a minute in each process, the others at `DEBUG`) and the claim expires with its `ttl`.
- **Context Manager Timeouts**: Entering a context manager (`async with CacheLock(...)`) invokes `acquire()`. If acquisition fails or times out, it raises `LockTimeoutError`.
- **TTL Expiration**: If a task takes longer than its `ttl` and fails to renew, the lock entry expires in the backend and becomes free. Another process or container can then acquire the lock while the original code is still running. Subsequent calls to `extend()` or `release()` by the original holder will safely return `False` without throwing an error. Always choose a `ttl` longer than the expected work, call `extend()` periodically during long-running operations, or pass `auto_extend=True`.
- **TTL Renewal (`extend`)**: `extend(ttl)` updates the key's TTL only while the lock is still owned by this holder instance, preventing race conditions on expired locks.
- **Automatic Renewal (`auto_extend=True`)**: After a successful `acquire()`, a background task calls `extend()` every third of the `ttl` the lock was acquired with, and `release()` stops it. Choose it when the work has no known upper bound; the `ttl` then only decides how soon the lock frees itself after the holder's process dies. Its limits:
    - The task runs on the event loop. Blocking the loop (synchronous I/O, a long CPU-bound step) for longer than the `ttl` lets the lock expire all the same.
    - It renews until `release()`. A holder that never releases keeps the lock for as long as its process lives, so use `async with`.
    - A renewal that fails because the backend cannot be reached is logged as a `WARNING` on the `fastapi_cachex.lock` logger (at most once a minute for all locks of the process, with the number of failures since the last warning; the others at `DEBUG`) and tried again at the next interval; a renewal that does not return in the time the lock has left counts as failed. Once a whole `ttl` has passed without a renewal, the lock has expired; the task marks it lost, logs a `WARNING` for that lock, and stops.
    - The task always renews to the `ttl` the lock was acquired with, so a different `ttl` set by your own `extend(ttl)` lasts only until the next renewal.
    - Memcached counts expiry in whole seconds, so an entry there lives up to one second less than its `ttl`, and `ttl=1` can expire before the first renewal. Use a `ttl` of at least 2 seconds on Memcached (this margin applies to every lock there, renewed or not).
- **Detecting a Lost Lock (`lost`)**: `lock.lost` becomes `True` when `extend()` (yours or the automatic one) or `release()` finds the lock expired or held by someone else, and stays `True` until the next `acquire()`. Read it during long work, or after the `async with` block (which ignores the result of `release()`), to learn that another holder may have run at the same time. `False` means only that nothing has been noticed: without `auto_extend` or your own `extend()` calls, an expiry is first seen at `release()`.
- **No Fencing Tokens**: The lock does not hand out a number that the protected resource could use to reject a stale holder's writes. A holder that paused past its `ttl` (a long GC pause, a suspended container) and then writes cannot be stopped by this lock, with or without `auto_extend`. If such a write would corrupt data, make the write itself conditional (a version column, a compare-and-set).
- **One Instance per Acquisition Rule**: A single `CacheLock` instance tracks its active ownership state. Re-entering or sharing a single `CacheLock` instance across concurrent tasks raises a `RuntimeError`. Instantiate a new `CacheLock` instance for each acquisition.
- **Not Re-entrant**: A task that acquires a lock name it already holds through another instance waits like any other caller, until the first instance releases it or it expires; with `auto_extend` it never expires, so the task waits forever. Pass the held lock down instead of acquiring the name again, or give the inner `acquire()` a `timeout`.
- **Namespace**: Lock keys live under their own `lock:` prefix by default (e.g. `lock:report:123`), separate from `CacheManager`'s `cache:`.
- **What else can remove a held lock**: A lock is an entry in the same backend as the cache, so a few things outside the lock can delete it before its `ttl`, and a second holder can then acquire it. The first holder learns of it only at its next renewal or at `release()` (`lost`).
    - `backend.clear()` on any backend, and a `clear_pattern()` that matches `lock:` keys. On Memcached, `clear()` is `flush_all` and wipes the whole server.
    - Memcached evicts entries under memory pressure, locks included, and so does Redis with `maxmemory` and any eviction policy other than `noeviction` (every lock has a TTL, so the `volatile-*` policies evict locks too).
    - `MemoryBackend(max_entries=...)` does not evict a held lock under the default `lock:` prefix (earlier versions did, so a client sending distinct query strings to a cached route could evict one). A lock with another `key_prefix` is evicted like any entry.

    A lock that must hold through these belongs on a backend of its own: a separate Memcached server, or a separate Redis server set to `noeviction`, that no cache traffic fills and nobody clears. A second Redis database on the cache's server is not enough: `maxmemory` and `FLUSHALL` apply to the whole server.
- **Backend**: Without `backend=`, a lock uses the backend registered with `BackendProxy.set()`. Unlike `@cache`, it does not fall back to a `MemoryBackend`: with no backend registered, `acquire()` raises `BackendNotFoundError`. A lock only excludes processes that share its backend, so a per-process `MemoryBackend` only coordinates tasks within one process.

> [!NOTE]
> `CacheLock` works on all built-in backends (`MemoryBackend`, `AsyncRedisCacheBackend`, `MemcachedBackend`).
> Redis uses `SET NX EX` and Lua scripts, Memcached uses `ADD` and `CAS`, and the memory backend's operations are atomic because none of them awaits between reading and writing (one event loop).

## Once per period across workers

A lock is the wrong tool for "run this job once an hour, whichever worker gets
there first": the lock is released when the job ends, and the next worker to
reach the same point takes it and runs the job again. Claim the period instead
with [`CacheManager.add()`](APP_CACHE.md), which stores a key only if it is
absent, atomically, and let the key expire with the period:

```python
from datetime import datetime, timezone

from fastapi_cachex import AppCache


async def send_digest_once_per_hour(cache: AppCache) -> None:
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
    if await cache.add(f"digest:{hour}", True, ttl=3600):
        # Exactly one worker gets True for this hour, however many call this.
        await send_digest()
```

The key names the period, so a worker that starts late in the hour finds it
taken, and the TTL only has to outlive the period. If the job can fail, delete
the key in that case (`await cache.delete(f"digest:{hour}")`) so another
worker may retry; otherwise the period is simply skipped. Use a `CacheLock`
when the job must not run concurrently but should run again as soon as the
previous run is over.

The full class signature and options are documented in the [API reference](api/lock.md).
