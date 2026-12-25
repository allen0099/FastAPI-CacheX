"""An entry `@cache` could not have stored is a miss (#658).

Whoever can write to the cache server could make a route answer any status and
any header line, for every client. The handler now runs instead, and what it
returns replaces the entry.
"""

from collections.abc import Callable
from dataclasses import replace

import pytest
from fastapi import FastAPI
from fastapi import Request
from fastapi import Response
from fastapi.testclient import TestClient

from fastapi_cachex import BackendProxy
from fastapi_cachex import cache
from fastapi_cachex import default_key_builder
from fastapi_cachex._stored_response import _could_be_stored
from fastapi_cachex._stored_response import _entry_for
from fastapi_cachex.types import CacheEntry


class _App:
    """A cached route, its handler's calls, and access to its stored entry."""

    def __init__(self, **cache_kwargs: object) -> None:
        self.calls = 0
        self.key = ""
        app = FastAPI()

        def key(request: Request) -> str:
            self.key = default_key_builder(request)
            return self.key

        @app.api_route("/r", methods=["GET", "HEAD"])
        @cache(ttl=60, key_builder=key, debug_header=True, **cache_kwargs)  # type: ignore[arg-type]
        async def r() -> Response:
            self.calls += 1
            response = Response("ok", media_type="text/plain", status_code=201)
            response.headers.append("Link", "</a>")
            response.headers.append("Link", "</b>")
            response.headers["X-Name"] = "a\ttab"
            return response

        self.client = TestClient(app, follow_redirects=False)

    async def tamper(self, change: Callable[[CacheEntry], CacheEntry]) -> None:
        """Store the route's entry, then a changed copy of it."""
        assert self.client.get("/r").headers["X-Cache"] == "MISS"
        entry = await BackendProxy.get().get(self.key)
        assert entry is not None
        await BackendProxy.get().set(self.key, change(entry), ttl=60)


def _with_header(name: str, value: str) -> Callable[[CacheEntry], CacheEntry]:
    return lambda entry: replace(entry, headers=(*entry.headers, (name, value)))


_TAMPERED = {
    "redirect": lambda e: replace(
        e, status_code=302, headers=(("location", "https://example.org"),)
    ),
    "error": lambda e: replace(e, status_code=500),
    "partial": lambda e: replace(e, status_code=206),
    "set-cookie": _with_header("Set-Cookie", "session=x"),
    "cr": _with_header("x-a", "a\rb"),
    "lf": _with_header("x-a", "a\nSet-Cookie: session=x"),
    "nul": _with_header("x-a", "a\0b"),
    "not latin-1": _with_header("x-a", "\u4e2d"),
    "name with a line break": _with_header("x-a\r\nset-cookie", "session=x"),
    "empty name": _with_header("", "x"),
    "media type": lambda e: replace(e, media_type="text/html\r\nset-cookie: a=b"),
    "media type not latin-1": lambda e: replace(e, media_type="text/\u4e2d"),
    "fingerprint": lambda e: replace(e, fingerprint='W/"a"\r\nset-cookie: a=b'),
}


@pytest.mark.parametrize("kind", list(_TAMPERED))
async def test_an_entry_cache_could_not_have_stored_is_replaced(kind: str) -> None:
    app = _App()
    await app.tamper(_TAMPERED[kind])

    miss = app.client.get("/r")

    assert (miss.status_code, miss.text) == (201, "ok")
    assert miss.headers["X-Cache"] == "MISS"
    assert "set-cookie" not in miss.headers
    assert "location" not in miss.headers
    assert app.calls == 2
    # Replaced although most kinds left it the ETag of the new response,
    # which otherwise means there is nothing to write.
    assert app.client.get("/r").headers["X-Cache"] == "HIT"
    assert app.calls == 2


async def test_what_cache_stores_is_still_served() -> None:
    """Repeated lines, a tab in a value, and a 2xx status."""
    app = _App()
    await app.tamper(lambda entry: entry)

    hit = app.client.get("/r")

    assert hit.headers["X-Cache"] == "HIT"
    assert hit.status_code == 201
    assert hit.headers.get_list("link") == ["</a>", "</b>"]
    assert hit.headers["x-name"] == "a\ttab"
    assert app.calls == 1


def test_a_latin_1_header_value_is_not_refused() -> None:
    """Not through the test client, which cannot read one."""
    response = Response("ok", headers={"X-Name": "\u00e9"})

    assert _could_be_stored(_entry_for(response, 'W/"x"', b"ok"))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"coalesce": True},
        {"stale": "revalidate", "stale_ttl": 60, "serve_stale": True},
        {"stale": "error", "stale_ttl": 60, "serve_stale": True},
    ],
    ids=["coalesce", "stale-revalidate", "stale-error"],
)
async def test_no_other_path_serves_a_refused_entry(kwargs: dict[str, object]) -> None:
    """A stale one is not sent either, before the refresh or for a failure."""
    app = _App(**kwargs)
    await app.tamper(lambda e: replace(e, status_code=302, stored_at=0.0))

    response = app.client.get("/r")

    assert (response.status_code, response.headers["X-Cache"]) == (201, "MISS")


async def test_a_validator_does_not_revive_a_refused_entry() -> None:
    app = _App()
    await app.tamper(lambda e: replace(e, status_code=302, fingerprint='W/"x"'))

    response = app.client.get("/r", headers={"If-None-Match": 'W/"x"'})

    assert response.status_code == 201


async def test_a_head_request_does_not_get_a_refused_entry() -> None:
    app = _App()
    await app.tamper(_TAMPERED["redirect"])

    assert app.client.head("/r").status_code == 201
