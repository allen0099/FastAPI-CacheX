# Production checklist

What to check before a FastAPI-CacheX app takes real traffic. Each item links
to the section that explains it; most are a line of configuration.

## Backend

- [ ] **Set the backend at startup.** Without one, `@cache` falls back to a
  per-process `MemoryBackend` and logs a `WARNING`: with several workers each
  has its own cache, and an invalidation reaches only one of them. That
  fallback also has no size limit. Use Redis
  or Memcached for more than one process
  ([Choosing a backend](BACKENDS.md#choosing-a-backend)).
- [ ] **Give every service and environment its own `key_prefix`.** With the
  default, two apps on one server read each other's values, share lock names
  and tags, and one's `clear()` wipes the other's entries
  ([Choosing a backend](BACKENDS.md#choosing-a-backend)).
- [ ] **Make the backend fail fast.** By default a request takes seconds to
  give up on a Redis that is down. Set short timeouts and
  `retry=Retry(NoBackoff(), 0)` on the backend (`retries=0` in `RedisConfig`)
  ([Failing fast when Redis is down](BACKENDS.md#failing-fast-when-redis-is-down));
  on Memcached, `connect_timeout` and `timeout` ([Memcached](BACKENDS.md#memcached)).
- [ ] **Size the Redis connection pool.** redis-py 8 allows 100 connections
  per client and fails a command over that at once, which `@cache` treats as
  an outage. Use a `BlockingConnectionPool` sized for the requests one worker
  serves at once ([Connection pool size](BACKENDS.md#redis-pool-size)).
- [ ] **Let only your app write to the cache server.** `@cache` refuses an entry
  it could not have stored, such as a redirect or a `Set-Cookie`, but it
  replays the body and the other headers as they are: a password or ACL and a
  private network keep others from choosing them
  ([URLs, TLS, ACL users and Sentinel](BACKENDS.md#redis-connecting)).
- [ ] **Close the backend on shutdown**, in the app's lifespan
  ([Closing a backend](BACKENDS.md#closing-a-backend)).

## Who sees what

- [ ] **Know which routes are per user.** A request with `Authorization`, a
  session, an API key or a cookie the route's dependencies read bypasses the
  backend. `public=True` shares one entry with every caller, so use it only
  when the response is the same for everyone. `cache_authorized=True` works
  only when the key tells callers apart: a `key_builder` that adds the user,
  or `vary` on a credential header such as `Authorization` or `X-API-Key`
  ([Requests with credentials](HTTP_CACHING.md#requests-with-credentials),
  [Authenticated endpoints](HTTP_CACHING.md#authenticated-endpoints)).
- [ ] **Set a secret if you `vary` on a credential header.** The key then holds
  a hash of the credential, which someone who can read the keys can test
  guesses against. `set_vary_secret()` or `FASTAPI_CACHEX_VARY_SECRET`, the
  same in every process, prevents that
  ([Keying the digests with a secret](HTTP_CACHING.md#vary-secret)).
- [ ] **Put the tenant into the key** if one host serves several
  ([Several tenants](HTTP_CACHING.md#tenants)).
- [ ] **Vary on every header the response depends on**, such as
  `Accept-Language`; without it the first variant is served to everyone
  ([Varying on request headers](HTTP_CACHING.md#varying-on-request-headers)).
  A `WARNING` names a `Header()` parameter, a body or an authenticated
  `request.user` that the key leaves out
  ([Inputs the key leaves out](HTTP_CACHING.md#unkeyed-inputs)).
- [ ] **Leave `debug_header` off.** `X-Cache-Reason` tells a client that its
  request carried a session or that the backend failed
  ([Telling a hit from a miss](HTTP_CACHING.md#telling-a-hit-from-a-miss)).
- [ ] **Protect the monitoring routes.** `add_routes()` has no
  authentication of its own; pass `dependencies=[Depends(...)]` that checks an
  admin, and do not poll the routes: each request loads the whole cache into
  memory ([Monitoring routes](HTTP_CACHING.md#monitoring-routes)).

## Load and outages

- [ ] **Bound the cache's size.** Every distinct query string of a cached route
  gets an entry, so a client can grow the cache at will. Set
  `MemoryBackend(max_entries=...)`, or Redis `maxmemory` with an evicting
  policy; Memcached is bounded by its memory limit
  ([Query strings clients vary](HTTP_CACHING.md#varying-query-strings)).
- [ ] **Accept only your own hosts.** The host is part of the key, so a client
  that makes up `Host` headers fills the cache with entries no one else
  requests. Let the reverse proxy reject unknown hosts, or add
  `TrustedHostMiddleware` ([Cache keys](HTTP_CACHING.md#cache-keys)).
- [ ] **Coalesce expensive routes.** `coalesce=True` runs the handler once per
  key in each worker for concurrent misses, also while the backend is down;
  `coalesce="distributed"` once across workers
  ([Concurrent misses](HTTP_CACHING.md#concurrent-misses)). This matters most
  for a tag shared by many entries: they all become a miss at once when it is
  invalidated, and
  [30 days after its version was set](APP_CACHE.md#group-invalidation-on-memcached).
- [ ] **Decide what a route does when the handler fails or is slow.**
  `serve_stale` keeps answering from an expired entry
  ([Serving stale responses](HTTP_CACHING.md#serving-stale-responses)).
- [ ] **Choose `fail_open`.** By default a backend error in `@cache` is
  logged and the request runs uncached; `fail_open=False` turns it into an error
  ([When the backend fails](HTTP_CACHING.md#when-the-backend-fails)).

## Writes and deploys

- [ ] **Invalidate after every write**, with `invalidate()`,
  `invalidate_path()` or tags; tags also work on Memcached
  ([Clearing the cache](HTTP_CACHING.md#clearing-the-cache)).
- [ ] **Handle an invalidation that fails during an outage**: it raises after
  your write has committed
  ([When the backend is down during a write](HTTP_CACHING.md#invalidating-during-an-outage)).
- [ ] **Pick each `ttl` for how stale the data may be.** It is the longest
  an invalidation that never ran leaves old data in place (`ttl + stale_ttl`
  with `serve_stale`).
- [ ] **Plan for deploys that change a response's shape**: old entries are
  served until they expire unless the prefix, the key or a tag changes
  ([Choosing a backend](BACKENDS.md#choosing-a-backend)).

## Observing it

- [ ] **Count hits, misses and errors** with `set_event_handler()`
  ([Counting hits and misses](HTTP_CACHING.md#counting-hits-and-misses)).
- [ ] **Keep the library's log warnings**: `@cache` logs backend failures at
  `WARNING` on the `fastapi_cachex.cache` logger, at most once a minute per
  kind, so alert on the first one rather than on their number;
  `CacheManager`, `CacheLock` and invalidation raise instead
  ([When the backend fails](HTTP_CACHING.md#when-the-backend-fails)).
- [ ] **Test with a fresh cache per test**, and turn the cache off where a
  test needs every request to run the handler ([Testing your app](TESTING.md)).
