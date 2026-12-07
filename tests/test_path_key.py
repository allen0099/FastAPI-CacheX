"""The path component of an HTTP key is the decoded path FastAPI routes on (#637)."""

import fnmatch
import json
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import quote

import pytest
from fastapi import FastAPI
from fastapi import Request
from fastapi.testclient import TestClient

from fastapi_cachex import BackendProxy
from fastapi_cachex import cache
from fastapi_cachex import invalidate_path
from fastapi_cachex.backends import MemoryBackend
from fastapi_cachex.cache_key import CacheKey


def _echo_app() -> tuple[FastAPI, list[str]]:
    seen: list[str] = []
    app = FastAPI()

    @app.get("/greet/{name}")
    @cache(ttl=60)
    async def greet(name: str) -> str:
        seen.append(name)
        return name

    @app.post("/forget")
    async def forget(request: Request, path: str) -> bool:
        return await invalidate_path(request, path)

    return app, seen


async def _get(app: FastAPI, path: str) -> Any:
    """GET the decoded ``path`` as a server decodes it: once.

    ``TestClient`` decodes the path twice, so it cannot send one holding a
    literal ``%23``.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": quote(path).encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }
    body = bytearray()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        if message["type"] == "http.response.body":
            body.extend(message.get("body", b""))

    await app(scope, receive, send)
    return json.loads(body)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("bob#x", "bob%23x"),
        ("a?b", "a%3Fb"),
        ("a\\b", "a%5Cb"),
        ("sho\nes", "shoes"),
        ("sho\tes", "shoes"),
        ("bob#x", "bob"),
        ("a?b", "a"),
    ],
)
async def test_paths_the_handler_tells_apart_get_their_own_entries(
    first: str, second: str
) -> None:
    app, seen = _echo_app()

    one = await _get(app, f"/greet/{first}")
    two = await _get(app, f"/greet/{second}")

    assert [one, two] == [first, second]
    assert seen == [first, second]


def test_an_ordinary_path_keeps_its_key() -> None:
    backend = MemoryBackend()
    BackendProxy.set(backend)
    app, _ = _echo_app()

    TestClient(app).get("/greet/b%C3%B6b%20x")

    assert list(backend.cache) == ["http:v3|http|GET|testserver|/greet/böb x|"]


@pytest.mark.parametrize(
    ("sent", "written"),
    [
        ("a%3Fb", "/greet/a%3Fb"),  # a "?" as request.url.path writes it
        ("bob%23x", "/greet/bob%23x"),  # a "#" as current Starlette writes it
        ("bob%23x", "/greet/bob#x"),  # or as it is
        ("a%5Cb", "/greet/a%5Cb"),
        ("100%25", "/greet/100%"),  # a literal "%" as it is
    ],
)
def test_invalidate_path_finds_the_entry(sent: str, written: str) -> None:
    app, seen = _echo_app()
    client = TestClient(app)
    client.get(f"/greet/{sent}")

    assert client.post("/forget", params={"path": written}).json() is True
    client.get(f"/greet/{sent}")
    assert len(seen) == 2


@pytest.mark.parametrize(
    ("sent", "written"),
    [
        ("a%3Fb", "/greet/a%3Fb"),
        ("bob%23x", "/greet/bob#x"),
        ("100%25", "/greet/100%"),
    ],
)
async def test_clear_path_finds_the_entry(sent: str, written: str) -> None:
    backend = MemoryBackend()
    BackendProxy.set(backend)
    app, _ = _echo_app()
    TestClient(app).get(f"/greet/{sent}")

    assert await backend.clear_path(written) == 1


def test_a_decoded_path_round_trips_through_the_key() -> None:
    key = CacheKey(scheme="http", method="GET", host="h", path="/a?b#c\n%|d")

    assert CacheKey.parse(key.to_str()) == key


def test_the_redis_glob_reads_a_path_as_clear_path_does() -> None:
    decoded = CacheKey(scheme="http", method="GET", host="h", path="/a?b").to_str()

    assert fnmatch.fnmatchcase(decoded, CacheKey.path_glob("/a%3Fb"))
    assert CacheKey.path_glob("/100%") != CacheKey.path_glob("/100")


async def test_invalidate_path_reaches_both_readings_of_a_percent_escape() -> None:
    """``%23`` names a ``#`` and a literal ``%23`` alike; both entries go."""
    app, seen = _echo_app()
    await _get(app, "/greet/a%23b")
    await _get(app, "/greet/a#b")
    caller = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/forget",
            "headers": [(b"host", b"testserver")],
            "query_string": b"",
            "scheme": "http",
            "server": ("testserver", 80),
        }
    )

    assert await invalidate_path(caller, "/greet/a%23b") is True
    await _get(app, "/greet/a%23b")
    await _get(app, "/greet/a#b")

    assert seen == ["a%23b", "a#b", "a%23b", "a#b"]


async def test_clear_path_reaches_a_literal_percent_escape() -> None:
    backend = MemoryBackend()
    BackendProxy.set(backend)
    app, _ = _echo_app()
    await _get(app, "/greet/a%23b")

    assert await backend.clear_path("/greet/a%23b") == 1


def test_the_redis_glob_matches_both_readings_of_a_percent_escape() -> None:
    glob = CacheKey.path_glob("/a%23b")
    literal = CacheKey(scheme="http", method="GET", host="h", path="/a%23b")
    decoded = CacheKey(scheme="http", method="GET", host="h", path="/a#b")

    assert fnmatch.fnmatchcase(literal.to_str(), glob)
    assert fnmatch.fnmatchcase(decoded.to_str(), glob)
