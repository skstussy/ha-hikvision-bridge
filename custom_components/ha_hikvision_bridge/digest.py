from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.request import parse_http_list, parse_keqv_list


@dataclass
class RequestCounter:
    """Transport attempts for a single diagnostic run, including challenges."""

    attempts: int = 0


class DigestAuth:
    def __init__(self, username: str, password: str) -> None:
        self.username = username
        self.password = password
        self.realm: str | None = None
        self.nonce: str | None = None
        self.qop = "auth"
        self.algorithm = "MD5"
        self.opaque: str | None = None
        self.stale = False
        self.nc = 0

    def _hash(self, value: str) -> str:
        algorithm = {"MD5": "md5", "SHA-256": "sha256"}[self.algorithm]
        return hashlib.new(algorithm, value.encode("utf-8")).hexdigest()

    def parse(self, header: str) -> None:
        self.reset()
        scheme, _, challenge = header.strip().partition(" ")
        if scheme.lower() != "digest":
            raise ValueError("Expected an HTTP Digest challenge")
        parts = {k.lower(): v for k, v in parse_keqv_list(parse_http_list(challenge)).items()}
        algorithm = parts.get("algorithm", "MD5").upper()
        if algorithm not in {"MD5", "SHA-256"}:
            raise ValueError("Unsupported HTTP Digest algorithm")
        if "auth" not in [item.strip().lower() for item in parts.get("qop", "auth").split(",")]:
            raise ValueError("Unsupported HTTP Digest protection")
        self.realm = parts.get("realm")
        self.nonce = parts.get("nonce")
        self.algorithm = algorithm
        self.opaque = parts.get("opaque")
        self.stale = str(parts.get("stale", "")).lower() == "true"

    def ready(self) -> bool:
        return bool(self.realm and self.nonce)

    def reset(self) -> None:
        self.realm = None
        self.nonce = None
        self.opaque = None
        self.qop = "auth"
        self.algorithm = "MD5"
        self.stale = False
        self.nc = 0

    def build(self, method: str, uri: str) -> str:
        if not self.ready():
            raise ValueError("Digest challenge not initialized")

        if uri.startswith("http://") or uri.startswith("https://"):
            parsed = urlsplit(uri)
            uri = parsed.path or "/"
            if parsed.query:
                uri = f"{uri}?{parsed.query}"

        self.nc += 1
        nc_value = f"{self.nc:08x}"
        cnonce = self._hash(os.urandom(8).hex())

        ha1 = self._hash(f"{self.username}:{self.realm}:{self.password}")
        ha2 = self._hash(f"{method.upper()}:{uri}")
        response = self._hash(f"{ha1}:{self.nonce}:{nc_value}:{cnonce}:{self.qop}:{ha2}")

        parts = [
            f'username="{self.username}"',
            f'realm="{self.realm}"',
            f'nonce="{self.nonce}"',
            f'uri="{uri}"',
            f'response="{response}"',
            f"qop={self.qop}",
            f"nc={nc_value}",
            f'cnonce="{cnonce}"',
        ]
        if self.opaque:
            parts.append(f'opaque="{self.opaque}"')
        if self.algorithm:
            parts.append(f"algorithm={self.algorithm}")
        return "Digest " + ", ".join(parts)

    async def async_get_authorization(
        self,
        session,
        method: str,
        uri: str,
        *,
        body: str | bytes | None = None,
        verify_ssl: bool = False,
        counter: RequestCounter | None = None,
    ) -> str:
        if self.ready():
            return self.build(method, uri)

        if counter is not None:
            counter.attempts += 1
        async with session.request(
            method,
            uri,
            data=body,
            ssl=verify_ssl,
            allow_redirects=False,
        ) as resp:
            www_auth = resp.headers.get("WWW-Authenticate", "")
            if resp.status != 401 or not www_auth:
                raise ValueError(f"Digest challenge request failed with status {resp.status}")
            self.parse(www_auth)

        if not self.ready():
            raise ValueError("Digest challenge not initialized")
        return self.build(method, uri)
