"""``set_vary_secret()`` and the per-process key of ``key_ref`` (#638)."""

import hashlib
import hmac
import logging
import os
import subprocess
import sys
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi import Request
from fastapi.testclient import TestClient

import fastapi_cachex
from fastapi_cachex import BackendProxy
from fastapi_cachex import cache
from fastapi_cachex import invalidate
from fastapi_cachex import invalidate_path
from fastapi_cachex import set_vary_secret
from fastapi_cachex.types import log_ref

SECRET = "0123456789abcdef" * 2  # 32 bytes, the shortest accepted
OTHER_SECRET = "fedcba9876543210" * 2
TOKEN = "Bearer token-a"
BASE_KEY = "http:v3|http|GET|testserver|/me|"
PLAIN = "sha256:" + hashlib.sha256(TOKEN.encode()).hexdigest()


def _keyed(secret: str) -> str:
    return (
        "hmac-sha256:" + hmac.new(secret.encode(), TOKEN.encode(), "sha256").hexdigest()
    )


def _client() -> TestClient:
    app = FastAPI()

    @app.get("/me")
    @cache(ttl=60, vary=["Authorization"], cache_authorized=True, debug_header=True)
    async def me() -> dict[str, int]:
        return {"n": 1}

    @app.put("/me")
    async def update(request: Request) -> bool:
        return await invalidate_path(request, "/me", vary=["Authorization"])

    @app.delete("/me")
    async def drop(request: Request) -> bool:
        get = Request({**request.scope, "method": "GET"}, request.receive)
        return await invalidate(get, vary=["Authorization"])

    return TestClient(app, headers={"Authorization": TOKEN})


async def _keys() -> list[str]:
    return await BackendProxy.get().get_all_keys()


async def test_the_secret_is_read_when_a_key_is_built() -> None:
    """Set after the route is decorated, as an app's lifespan does."""
    client = _client()

    client.get("/me")
    set_vary_secret(SECRET)
    first = client.get("/me")
    again = client.get("/me")
    anonymous = client.get("/me", headers={"Authorization": ""})

    # The plain entry is not read: the marker keeps the two kinds apart.
    assert first.headers["x-cache"] == "MISS"
    assert again.headers["x-cache"] == "HIT"
    assert anonymous.headers["x-cache"] == "MISS"
    assert sorted(await _keys()) == sorted(
        [
            f"{BASE_KEY}|authorization={PLAIN}",
            f"{BASE_KEY}|authorization={_keyed(SECRET)}",
            f"{BASE_KEY}|authorization=",
        ]
    )


async def test_another_secret_gives_another_key_and_none_the_plain_one() -> None:
    client = _client()

    for secret in (SECRET, OTHER_SECRET, None):
        set_vary_secret(secret)
        assert client.get("/me").headers["x-cache"] == "MISS"

    assert await _keys() == [
        f"{BASE_KEY}|authorization={digest}"
        for digest in (_keyed(SECRET), _keyed(OTHER_SECRET), PLAIN)
    ]


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_invalidation_builds_the_keyed_component(method: str) -> None:
    set_vary_secret(SECRET)
    client = _client()
    client.get("/me")

    assert client.request(method, "/me").json() is True
    assert await _keys() == []


async def test_whitespace_around_the_secret_is_dropped() -> None:
    """A worker that read it from a file must agree with one that did not."""
    set_vary_secret(f"{SECRET}\n")
    _client().get("/me")

    assert await _keys() == [f"{BASE_KEY}|authorization={_keyed(SECRET)}"]


@pytest.mark.parametrize("secret", ["", " " * 40, SECRET[:-1], SECRET[:-1] + "\n"])
async def test_a_short_secret_is_refused_without_showing_it(secret: str) -> None:
    set_vary_secret(OTHER_SECRET)

    with pytest.raises(ValueError, match="at least 32 bytes") as raised:
        set_vary_secret(secret)

    assert SECRET[:-1] not in str(raised.value)
    # The one set before stays in force.
    _client().get("/me")
    assert await _keys() == [f"{BASE_KEY}|authorization={_keyed(OTHER_SECRET)}"]


@pytest.mark.parametrize("secret", [SECRET.encode(), 1, False])
def test_the_secret_must_be_a_str(secret: Any) -> None:
    with pytest.raises(TypeError, match=f"str or None, got {type(secret).__name__}"):
        set_vary_secret(secret)


async def test_the_secret_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        set_vary_secret(SECRET)
        _client().get("/me")

    assert "hmac-sha256:" in caplog.text
    assert SECRET not in caplog.text


def _run(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - code of this file
        [sys.executable, "-c", code],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


_PRINT_COMPONENT = f"""
from fastapi import Request
from fastapi_cachex._vary import _vary_components
headers = [(b"authorization", {TOKEN.encode()!r})]
request = Request({{"type": "http", "headers": headers}})
print(_vary_components(request, {{"Authorization": None}})[0])
"""


def test_the_environment_variable_sets_the_secret() -> None:
    result = _run(_PRINT_COMPONENT, FASTAPI_CACHEX_VARY_SECRET=SECRET)

    assert result.stdout.strip() == f"authorization={_keyed(SECRET)}", result.stderr


@pytest.mark.parametrize("value", ["", SECRET[:-1]])
def test_a_bad_environment_variable_stops_the_import(value: str) -> None:
    """Going on would write the unkeyed digests the variable was to replace."""
    result = _run("import fastapi_cachex", FASTAPI_CACHEX_VARY_SECRET=value)

    assert result.returncode != 0
    assert "ValueError: the vary secret" in result.stderr
    assert "FASTAPI_CACHEX_VARY_SECRET" in result.stderr
    assert SECRET[:-1] not in result.stderr


def test_set_vary_secret_is_exported() -> None:
    assert "set_vary_secret" in fastapi_cachex.__all__


# --- key_ref ---


def test_key_ref_is_stable_in_a_process_and_not_a_plain_digest() -> None:
    ref = log_ref("lock:user:83117")

    assert ref == log_ref("lock:user:83117")
    assert ref != log_ref("lock:user:83118")
    assert len(ref) == 12
    assert ref != hashlib.sha256(b"lock:user:83117").hexdigest()[:12]
    # Any str a key can hold: a lone surrogate too.
    assert len(log_ref("\udcff")) == 12


def test_key_ref_differs_between_processes() -> None:
    code = "from fastapi_cachex.types import log_ref; print(log_ref('user:1'))"
    refs = {_run(code).stdout.strip(), _run(code).stdout.strip(), log_ref("user:1")}

    assert len(refs) == 3


def test_every_key_ref_is_logged_with_its_key_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error or a warning shows only the reference, which nobody can compute."""
    with caplog.at_level(logging.DEBUG, logger="fastapi_cachex.types"):
        ref = log_ref("lock:user:83117")

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.DEBUG, f"key_ref={ref} key=lock:user:83117")
    ]
