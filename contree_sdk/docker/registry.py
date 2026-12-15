"""Resolve Docker registry references to immutable manifests over HTTPS."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from http import HTTPStatus
from typing import TypeAlias
from urllib.error import HTTPError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from urllib.request import Request, parse_http_list, parse_keqv_list, urlopen

from contree_client.models import ImageImportRegistry, ImageImportRegistryCredentials

from contree_sdk.docker.kw_from import normalize_registry_url


MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))
DIGEST = re.compile(r"(?:sha256:[0-9a-f]{64}|sha512:[0-9a-f]{128})")


BufferedFetch: TypeAlias = tuple[Mapping[str, str], bytes]


def _get(request: Request, timeout: int) -> BufferedFetch:
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            return {key.lower(): value for key, value in response.headers.items()}, response.read()
    except HTTPError as error:
        error.close()
        raise


def validate_digest(value: str) -> str:
    if not DIGEST.fullmatch(value):
        raise ValueError("Expected a sha256 or sha512 registry manifest digest")
    return value


@dataclass(frozen=True)
class RegistryReference:
    source: ImageImportRegistry = field(repr=False)
    host: str
    repository: str
    tag: str | None
    digest: str | None

    @classmethod
    def parse(cls, source: str | ImageImportRegistry) -> RegistryReference:
        registry = ImageImportRegistry(url=source) if isinstance(source, str) else source
        ref = registry.url.removeprefix("docker://")
        if not ref.strip():
            raise ValueError("image source must not be empty")
        authority, slash, _ = ref.partition("/")
        # An embedded password could reach ConTree in the image import URL.
        if slash and "@" in authority:
            raise ValueError("Pass registry credentials via ImageImportRegistry.credentials")

        name = normalize_registry_url(ref).removeprefix("docker://")
        if ref.startswith("localhost/"):
            # localhost is a registry even without a port. Drop the implicit Docker Hub
            # prefix so the manifest request goes to the intended registry.
            name = name.removeprefix("docker.io/")
        host, _, path = name.partition("/")
        path, at, digest = path.partition("@")
        repository, colon, tag = path.partition(":")
        return cls(registry, host, repository, tag if colon else None, validate_digest(digest) if at else None)

    @property
    def name(self) -> str:
        name = f"{self.host}/{self.repository}"
        if self.tag is not None:
            name += ":" + self.tag
        if self.digest is not None:
            name += "@" + self.digest
        return name

    @property
    def manifest_url(self) -> str:
        host = "registry-1.docker.io" if self.host == "docker.io" else self.host
        reference = quote(self.digest or self.tag or "", safe=":")
        return f"https://{host}/v2/{quote(self.repository)}/manifests/{reference}"

    def pinned(self, digest: str) -> ImageImportRegistry:
        return replace(self.source, url=f"docker://{self.host}/{quote(self.repository)}@{digest}")

    def sync_resolve_digest(self, timeout: int) -> str:
        if self.digest is not None:
            return self.digest
        manifest = Request(self.manifest_url, headers={"Accept": MANIFEST_TYPES})  # noqa: S310
        try:
            return manifest_digest(_get(manifest, timeout))
        except HTTPError as error:
            token_request = self._token_request(error.code, error.url, error.headers.get("WWW-Authenticate", ""))
            if token_request is None:
                raise
        _, body = _get(token_request, timeout)
        manifest.add_unredirected_header("Authorization", bearer_header(body))
        return manifest_digest(_get(manifest, timeout))

    async def async_resolve_digest(self, timeout: int) -> str:
        if self.digest is not None:
            return self.digest
        headers = {"Accept": MANIFEST_TYPES}
        try:
            import aiohttp
        except ImportError:
            import httpx

            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                response = await client.get(self.manifest_url, headers=headers)
                token_request = self._token_request(
                    response.status_code, str(response.url), response.headers.get("WWW-Authenticate", "")
                )
                if token_request is not None:
                    token = await client.get(token_request.full_url, headers=token_request.header_items())
                    token.raise_for_status()
                    headers["Authorization"] = bearer_header(token.content)
                    response = await client.get(self.manifest_url, headers=headers)
                response.raise_for_status()
                return manifest_digest((response.headers, response.content))

        async def read_success(response: aiohttp.ClientResponse) -> bytes:
            response.raise_for_status()
            # aiohttp accepts terminal redirects such as 304, which have no usable body.
            if not HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES:
                raise ValueError(f"Unexpected registry response status {response.status}")
            return await response.read()

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
            async with session.get(self.manifest_url, headers=headers) as response:
                token_request = self._token_request(
                    response.status, str(response.url), response.headers.get("WWW-Authenticate", "")
                )
                if token_request is None:
                    return manifest_digest((response.headers, await read_success(response)))
            async with session.get(token_request.full_url, headers=token_request.header_items()) as token:
                headers["Authorization"] = bearer_header(await read_success(token))
            async with session.get(self.manifest_url, headers=headers) as response:
                return manifest_digest((response.headers, await read_success(response)))

    def _token_request(self, status: int, url: str, authenticate: str) -> Request | None:
        if status != HTTPStatus.UNAUTHORIZED:
            return None
        origin = urlsplit(url)
        scheme, _, challenge = authenticate.partition(" ")
        if (
            scheme.lower() != "bearer"
            or origin.scheme != "https"
            or origin.netloc.lower() != urlsplit(self.manifest_url).netloc.lower()
        ):
            return None
        fields = parse_keqv_list(parse_http_list(challenge))
        realm = urlsplit(fields.get("realm", ""))
        if realm.scheme != "https" or not realm.hostname or realm.username is not None:
            raise ValueError("Registry bearer token realm must be an absolute HTTPS URL")
        params = {"scope": fields.get("scope") or f"repository:{self.repository}:pull"}
        if service := fields.get("service"):
            params["service"] = service
        query = [(key, value) for key, value in parse_qsl(realm.query, keep_blank_values=True) if key not in params]
        query.extend(params.items())
        request = Request(realm._replace(query=urlencode(query)).geturl())  # noqa: S310
        credentials = self.source.credentials
        if isinstance(credentials, ImageImportRegistryCredentials) and isinstance(credentials.username, str):
            password = credentials.password if isinstance(credentials.password, str) else ""
            encoded = base64.b64encode(f"{credentials.username}:{password}".encode()).decode("ascii")
            request.add_unredirected_header("Authorization", f"Basic {encoded}")
        return request


def bearer_header(body: bytes) -> str:
    data = json.loads(body)
    token = data.get("token") or data.get("access_token")
    if not isinstance(token, str) or not token:
        raise ValueError("Registry authentication returned no bearer token")
    return f"Bearer {token}"


def manifest_digest(response: BufferedFetch) -> str:
    headers, body = response
    digest = headers.get("docker-content-digest")
    if digest is None:
        return "sha256:" + hashlib.sha256(body).hexdigest()
    algorithm, expected = validate_digest(digest).split(":")
    if hashlib.new(algorithm, body).hexdigest() != expected:
        raise ValueError("Docker-Content-Digest does not match the manifest body")
    return digest
