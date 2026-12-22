# CLAUDE.md

Guidance for Claude Code in this repository: what the code, `pyproject.toml` and the docs do not make obvious, and the reason where a rule has one.

`fastapi_cachex` (PyPI `fastapi-cachex`) gives FastAPI an HTTP cache (`@cache`), an application cache (`CacheManager`, `@cached`) and a distributed lock (`CacheLock`), on pluggable backends (memory, Redis, Memcached).

Where to look first:

- `docs/en/DEVELOPMENT.md`: contributor guide. "Where a request goes" maps each step of an `@cache` request to its module; read "The `@cached` fast path and pydantic" before changing `_plain_schema.py`.
- `docs/en/BACKENDS.md`, "Atomic backend primitives": the contract a backend must meet.
- Module docstrings: they are thorough and explain why the code is the way it is.

## Commands

Use `uv` for everything. Set up with `uv sync --group dev --all-extras`.

| Task | Command |
|---|---|
| Tests | `uv run pytest` |
| Tests with the 90% coverage floor | `uv run pytest --cov=fastapi_cachex` |
| Everything pre-commit checks (ruff, typos, lock file, strict mypy) | `uv run pre-commit run --all-files` |
| Type checks CI runs and pre-commit does not | `uv run mypy tests` and `uv run mypy scripts` |
| Oldest supported dependencies, Python 3.11 | `uv run tox -e lowest` |
| Newest dependencies, ignoring `uv.lock` | `uv run tox -e newest` |
| Docs, after `uv sync --group dev --group docs --all-extras` | `uv run zensical build --strict -f zensical.toml`, and again with `-f zensical.zh-TW.toml` |

A change is ready to commit when the tests, pre-commit and both extra mypy commands pass. Build the docs too if you touched `docs/`, `zensical*.toml`, a docs dependency, `examples/`, `README.md`, `CHANGELOG.md` or a public docstring. Run `tox -e lowest` if you changed a dependency's lower bound or started using a newer API of one.

- pre-commit sees only files git knows about, and ruff rewrites files. Check `git status`, `git add -A`, run it, then re-add and re-run until it passes.
- Redis and Memcached tests are skipped unless `CACHEX_TEST_REDIS_PORT` / `CACHEX_TEST_MEMCACHED_PORT` are set, so a green run may not have tested those backends. Set them when you change a backend, the codec, the lock or tags, and say in your report whether the live tests ran.
- Those tests delete data on the server they connect to. Use only a throwaway container: `scripts/start-redis-server.sh` (port 6380) and `scripts/start-memcache-server.sh` (11212). If a port is taken, check `docker ps`: reuse the server only if it is `cachex-test-redis` or `cachex-test-memcached`, and otherwise `docker run` one on another port.

## Invariants that span modules

### HTTP cache

- Keys are `http:v3|scheme|method|host|path|query`, plus any extra components. Build and parse them only through `CacheKey` (`cache_key.py`), including in `clear_path`, `routes.py` and the backends; the one exception is `_append_key_components`, which appends the `vary` parts to a built key. It escapes client-controlled parts so that they cannot inject the `|` separator, and replaces a query over 200 bytes with its SHA-256.
- Changing the key format means bumping `HTTP_KEY_FORMAT_TAG`.
- `invalidate()` and `invalidate_path()` delete both the http and the https entry, since a write makes both stale.
- `@cache` fails open by default: a backend error is logged and counts as a miss, or the response is served without being stored.
- Only GET responses are stored. HEAD reads the GET entry, so its key is built as GET.

### Backend lookup

What happens when no backend is configured depends on the caller:

| Caller | Without a backend |
|---|---|
| `@cache`, `@cached` without `manager=`, the `CacheBackend` and `AppCache` dependencies | create a `MemoryBackend` |
| `CacheLock`, a directly built `CacheManager(...)` | raise `BackendNotFoundError` |
| Monitoring routes, `invalidate*()` | treat it as empty |

Create a proxy's instance lazily only through `ProxyBase.get_or_create`: sync dependencies run in threads, and it holds the lock.

### Backends

- `validate_ttl` and `validate_delta` run before any I/O in every backend. Floats and bools raise a `TypeError`.
- `BaseCacheBackend` has non-atomic fallbacks for `increment`, `get_and_delete`, `set_if_absent`, `delete_if_equals`, `expire_if_equals`, `set_if_equals` and `delete_many`, and looping ones for `get_many` and `set_many`. They exist for third-party backends. Every built-in backend overrides all of them, atomically or batched; `test_every_built_in_backend_overrides_the_fallbacks` checks that the overrides exist, not that they are atomic.
- `tests/backends/test_*_contract.py` runs shared tests against every backend, for TTL validation, counters, the batch methods, tags and `clear_pattern` (memory and Redis only). The other primitives are tested in each backend's own file, so a change to one needs a test in all three.
- Memcached cannot list keys: `clear_pattern`, `get_all_keys` and every `CacheManager.clear*` do nothing there but emit a `RuntimeWarning`. `MemcachedBackend.clear()` does work, but through `flush_all`, which wipes the whole server.
- Redis and Memcached keys carry `key_prefix` (default `fastapi_cachex:`); memory keys have none. `CacheManager` (`cache:`) and `CacheLock` (`lock:`) add their own prefix inside it.

### Tags (`_tags.py`)

- Each tag has a random version token under the backend key `tag:<name>`, kept for 30 days. A tagged `CacheEntry` records the versions it was written under and reads as a miss once any of them differs or is gone.
- Every code path that reads an entry must check `outdated`, or it serves invalidated data. Today those are `_read_entry` in `_route.py` and `get`, `get_many`, `has`, `add` and `get_or_set` in `CacheManager`.
- Call `versions_before` before the handler or factory runs and `versions_to_record` when storing. If the latter returns None, a tag may have been invalidated meanwhile: store nothing.
- Tags use only `get_many`, `set_many` and `set_if_absent`, which is why they work on Memcached. Keep it that way.

## Tests

- `filterwarnings = ["error"]`: assert an expected warning with `pytest.warns`. If a test only needs the side effect, silence that one warning locally, as `flush_memcached` in `tests/live_servers.py` does.
- `tests/conftest.py` gives every test a `MemoryBackend`, resets the proxies, and closes every backend a test builds. Redis and Memcached tests build their own backend.
- Check that a new test can fail: break the code it guards and see it fail. Commit or stash your work first, and confirm the commit landed (a hook can reject it), because restoring the file with `git checkout` also discards uncommitted changes to it.
- `tests/test_examples.py` runs `examples/*.py`, and the docs include those files as snippets, so editing an example edits the docs.

## Changes and releases

- **Changelog:** a change that users could notice adds `changelog.d/<issue>.<section>.md`; the format is in `changelog.d/README.md`. Edit `CHANGELOG.md` by hand only for a release notice directly under `## [Unreleased]`, or for an entry that belongs to no issue.
- **Docs:** change `docs/en/` and `docs/zh-TW/` together, with terms from `docs/GLOSSARY.zh-TW.md`. `DEVELOPMENT.md`, the API reference (`docs/en/api/`) and the changelog are English-only.
- **Breaking changes:** first ship a runtime warning in a release, then make the change in the next minor. Describe it in that minor's migration guide, `docs/en/MIGRATING_0_<minor>.md`, with its zh-TW copy and an entry in both `zensical*.toml` files.
- **No maintenance branches:** releases come only from `master`. Once breaking work for the next minor is merged, the current minor gets no more patch releases, so ask before merging it.
- **Releasing:** the maintainer decides when to release and which version. Dispatch `release.yml`, push a version tag or publish only when they ask for that release. The workflow sets `version` in `pyproject.toml`; never edit it by hand.
- **Rehearsing release notes:** `uv run python scripts/changelog_release.py --version X.Y.Z --changelog <copy of CHANGELOG.md> --fragments changelog.d --dry-run`. Without `--dry-run` it deletes the fragments it merged.
- **Public text:** this repository is public. Keep private project names, their code or settings, and details of your local machine out of commits, pull requests, issues, docs and changelog entries.
