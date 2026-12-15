import hashlib
import sys
from contextlib import asynccontextmanager
from email.message import Message
from functools import partial
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.error import HTTPError
from urllib.response import addinfourl

import aiohttp
import httpx
import pytest
from contree_client.models import ImageImportRegistry, ImageImportRegistryCredentials

from contree_sdk.docker.registry import RegistryReference
from tests.docs_fixtures import MANIFEST_BODY, MANIFEST_DIGEST


@pytest.fixture(params=["stdlib", "aiohttp", "httpx"])
def transport(request):
    return request.param


@pytest.fixture
def status_error(transport):
    return {"stdlib": HTTPError, "aiohttp": aiohttp.ClientResponseError, "httpx": httpx.HTTPStatusError}[transport]


@pytest.fixture
def resolve(transport, monkeypatch):
    async def run(source, handler):
        ref = RegistryReference.parse(source)
        if transport == "stdlib":

            def urlopen(req, timeout):
                assert timeout == 5
                response = handler(httpx.Request(req.get_method(), req.full_url, headers=req.header_items()))
                headers = Message()
                for key, value in response.headers.items():
                    headers[key] = value
                body = BytesIO(response.content)
                if not response.is_success:
                    raise HTTPError(req.full_url, response.status_code, response.reason_phrase, headers, body)
                return addinfourl(body, headers, req.full_url, response.status_code)

            monkeypatch.setattr("contree_sdk.docker.registry.urlopen", urlopen)
            digest = ref.sync_resolve_digest(timeout=5)
        else:
            if transport == "httpx":
                monkeypatch.setitem(sys.modules, "aiohttp", None)
                monkeypatch.setattr(
                    httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
                )
            else:

                @asynccontextmanager
                async def get(session, url, *, headers):
                    response = handler(httpx.Request("GET", url, headers=headers))

                    def raise_for_status():
                        if response.is_error:
                            raise aiohttp.ClientResponseError(
                                Mock(real_url=url), (), status=response.status_code, headers=response.headers
                            )

                    yield SimpleNamespace(
                        raise_for_status=raise_for_status,
                        url=url,
                        status=response.status_code,
                        headers=response.headers,
                        read=AsyncMock(return_value=response.content),
                    )

                monkeypatch.setattr(aiohttp.ClientSession, "get", get)
            digest = await ref.async_resolve_digest(timeout=5)
        return ref.pinned(digest)

    return run


@pytest.mark.parametrize("private", [False, True])
async def test_resolve_bearer_challenge(resolve, private):
    source = ImageImportRegistry(url="docker://ubuntu:noble")
    if private:
        source = ImageImportRegistry(
            url="docker://registry.example:5000/org/base:dev",
            credentials=ImageImportRegistryCredentials(username="user", password="pass"),
        )
    repo = "org/base" if private else "library/ubuntu"
    host = "registry.example:5000" if private else "registry-1.docker.io"
    tag = "dev" if private else "noble"
    calls = []

    def handler(request):
        assert request.method == "GET"
        calls.append(request.url.path)
        if request.url.host == "auth.example":
            assert dict(request.url.params) == {"service": "registry", "scope": f"repository:{repo}:pull"}
            assert request.headers.get("Authorization") == ("Basic dXNlcjpwYXNz" if private else None)
            return httpx.Response(200, json={"access_token": "pull-token"})
        assert str(request.url) == f"https://{host}/v2/{repo}/manifests/{tag}"
        assert "application/vnd.oci.image.index.v1+json" in request.headers["Accept"]
        if len(calls) == 1:
            assert "Authorization" not in request.headers
            return httpx.Response(
                401, headers={"WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="registry"'}
            )
        assert request.headers["Authorization"] == "Bearer pull-token"
        return httpx.Response(200, headers={"Docker-Content-Digest": MANIFEST_DIGEST}, content=MANIFEST_BODY)

    pinned = await resolve(source, handler)
    expected_host = host if private else "docker.io"
    assert pinned.url == f"docker://{expected_host}/{repo}@{MANIFEST_DIGEST}"
    assert pinned.credentials == source.credentials
    manifest_path = f"/v2/{repo}/manifests/{tag}"
    assert calls == [manifest_path, "/token", manifest_path]


@pytest.mark.parametrize("algorithm", [None, "sha256", "sha512"], ids=["no-header", "sha256", "sha512"])
async def test_digest_from_single_manifest_get(resolve, algorithm):
    expected = f"sha512:{hashlib.sha512(MANIFEST_BODY).hexdigest()}" if algorithm == "sha512" else MANIFEST_DIGEST
    headers = {"Docker-Content-Digest": expected} if algorithm else {}
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, headers=headers, content=MANIFEST_BODY)

    pinned = await resolve(ImageImportRegistry(url="ubuntu:noble"), handler)
    assert pinned.url == f"docker://docker.io/library/ubuntu@{expected}"
    assert calls == [("GET", "/v2/library/ubuntu/manifests/noble")]


async def test_basic_challenge_returns_401_without_sending_credentials(resolve, status_error):
    source = ImageImportRegistry(
        url="docker://registry.example/org/img:v1",
        credentials=ImageImportRegistryCredentials(username="user", password="pass"),
    )

    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert "Authorization" not in request.headers
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="registry"'})

    with pytest.raises(status_error):
        await resolve(source, handler)
    assert calls == ["/v2/org/img/manifests/v1"]


@pytest.mark.parametrize("with_credentials", [False, True])
async def test_url_credentials_rejected_before_registry_access(resolve, with_credentials):
    source = ImageImportRegistry(url="docker://user:pass@internal.example/team/base:v1")
    if with_credentials:
        source.credentials = ImageImportRegistryCredentials(username="different", password="secret")
    with pytest.raises(ValueError, match=r"ImageImportRegistry\.credentials"):
        await resolve(source, lambda _: pytest.fail("unexpected registry request"))


async def test_invalid_source_digest_rejected_before_registry_access(resolve):
    with pytest.raises(ValueError, match="digest"):
        await resolve(
            ImageImportRegistry(url="ubuntu@sha256:invalid"), lambda _: pytest.fail("unexpected registry request")
        )


async def test_registry_handles_repository_names(resolve):
    source = ImageImportRegistry(url="registry.example/Team/App:v1")

    def handler(request):
        assert request.url.path == "/v2/Team/App/manifests/v1"
        return httpx.Response(200, headers={"Docker-Content-Digest": MANIFEST_DIGEST}, content=MANIFEST_BODY)

    assert (await resolve(source, handler)).url == f"docker://registry.example/Team/App@{MANIFEST_DIGEST}"


async def test_pinned_input_needs_no_registry_access(resolve):
    source = ImageImportRegistry(url=f"docker://ghcr.io/team/image:v1@{MANIFEST_DIGEST}")
    pinned = await resolve(source, lambda _: pytest.fail("unexpected registry request"))
    assert pinned.url == f"docker://ghcr.io/team/image@{MANIFEST_DIGEST}"


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (401, {}, None),
        (404, {}, None),
        (200, {"Docker-Content-Digest": ""}, ValueError),
        (200, {"Docker-Content-Digest": "sha256:invalid"}, ValueError),
        (200, {"Docker-Content-Digest": "sha512:" + "0" * 128}, ValueError),
        (401, {"WWW-Authenticate": 'Bearer realm="http://insecure/token"'}, ValueError),
    ],
)
async def test_registry_failures_propagate(resolve, status_error, status, headers, error):
    with pytest.raises(error or status_error):
        await resolve(ImageImportRegistry(url="nebius/image"), lambda _: httpx.Response(status, headers=headers))


@pytest.mark.parametrize("fail_at", ["token", "retry"])
async def test_bearer_exchange_propagates_native_error(resolve, status_error, fail_at):
    challenge = httpx.Response(401, headers={"WWW-Authenticate": 'Bearer realm="https://auth.example/token"'})
    responses = [challenge]
    if fail_at == "retry":
        responses.append(httpx.Response(200, json={"token": "expired"}))
    responses.append(challenge)

    with pytest.raises(status_error):
        await resolve("ubuntu:noble", lambda _: responses.pop(0))
    assert not responses


async def test_terminal_304_cannot_supply_a_manifest(resolve, transport, status_error):
    with pytest.raises(ValueError if transport == "aiohttp" else status_error):
        await resolve("ubuntu:noble", lambda _: httpx.Response(304))
