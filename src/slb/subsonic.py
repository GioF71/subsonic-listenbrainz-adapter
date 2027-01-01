"""Minimal Subsonic/OpenSubsonic client.

Only the endpoints the adapter needs, with credentials never reaching a log line.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Self

import httpx

from .config import ResolvedFlavour, ServerConfig
from .log import redact_url

AUTH_ERROR_CODES = frozenset({40, 41, 42, 43, 44})


@dataclass(slots=True)
class ServerInfo:
    """Flavour metadata advertised by the OpenSubsonic response root."""

    detected_type: str | None = None
    server_version: str | None = None
    open_subsonic: bool | None = None


class SubsonicError(Exception):
    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class SubsonicAuthError(SubsonicError):
    """Credentials were rejected."""


class SubsonicNetworkError(SubsonicError):
    """The server could not be reached."""


class SubsonicClient:
    def __init__(
        self,
        server: ServerConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.server = server
        self.info = ServerInfo()
        self._client = httpx.Client(
            base_url=server.rest_url,
            timeout=server.timeout,
            verify=server.verify_tls,
            transport=transport,
            headers={"User-Agent": f"{server.client_name}/0.1"},
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    # -- auth -----------------------------------------------------------------

    def _auth_params(self) -> dict[str, str]:
        server = self.server
        if server.auth == "apikey":
            if not server.api_key:
                raise SubsonicAuthError(f"server {server.name!r}: api_key is not configured")
            return {"apiKey": server.api_key.reveal()}

        if server.auth == "token":
            if not server.api_key or not server.username:
                raise SubsonicAuthError(
                    f"server {server.name!r}: auth='token' needs username and api_key"
                )
            salt = secrets.token_hex(8)
            # md5 is mandated by the Subsonic token scheme.
            digest = hashlib.md5((server.api_key.reveal() + salt).encode("utf-8")).hexdigest()
            return {"u": server.username, "t": digest, "s": salt}

        if not server.password or not server.username:
            raise SubsonicAuthError(
                f"server {server.name!r}: auth='password' needs username and password"
            )
        return {"u": server.username, "p": server.password.reveal()}

    # -- transport ------------------------------------------------------------

    def _request(
        self,
        endpoint: str,
        params: Mapping[str, Any] | Sequence[tuple[str, Any]] | None = None,
    ) -> dict[str, Any]:
        query: list[tuple[str, Any]] = [
            ("c", self.server.client_name),
            ("v", self.server.api_version),
            ("f", "json"),
        ]
        query.extend(self._auth_params().items())
        if isinstance(params, Mapping):
            query.extend(params.items())
        elif params is not None:
            query.extend(params)

        path = f"{endpoint}.view"
        try:
            response = self._client.get(path, params=query)
        except httpx.HTTPError as exc:
            raise SubsonicNetworkError(
                f"{path}: {exc.__class__.__name__}: {redact_url(str(exc))}"
            ) from None

        if response.status_code == 401:
            raise SubsonicAuthError(f"{path}: authentication rejected (HTTP 401)")

        try:
            payload = response.json()
        except ValueError:
            raise SubsonicError(
                f"{path}: non-JSON response (HTTP {response.status_code})"
            ) from None

        body = payload.get("subsonic-response") or payload.get("subsonicResponse")
        if not isinstance(body, dict):
            raise SubsonicError(f"{path}: unexpected response shape")

        self._capture_info(body)

        if body.get("status") != "ok":
            error = body.get("error") or {}
            code = error.get("code")
            message = error.get("message") or f"request failed (HTTP {response.status_code})"
            text = f"{path}: {message}" + (f" (code {code})" if code is not None else "")
            if code in AUTH_ERROR_CODES:
                raise SubsonicAuthError(text, code=code)
            raise SubsonicError(text, code=code)

        return body

    def _capture_info(self, body: Mapping[str, Any]) -> None:
        """Remember the flavour root fields; absent fields keep their last known value."""
        raw_type = body.get("type")
        if raw_type:
            self.info.detected_type = str(raw_type)
        raw_version = body.get("serverVersion")
        if raw_version:
            self.info.server_version = str(raw_version)
        if "openSubsonic" in body:
            value = body.get("openSubsonic")
            if isinstance(value, bool):
                self.info.open_subsonic = value
            elif isinstance(value, str):
                self.info.open_subsonic = value.strip().lower() in {"1", "true", "yes", "on"}

    def flavour(self) -> ResolvedFlavour:
        return self.server.resolve_flavour(
            detected_type=self.info.detected_type,
            server_version=self.info.server_version,
            open_subsonic=self.info.open_subsonic,
        )

    # -- endpoints ------------------------------------------------------------

    def ping(self) -> dict[str, Any]:
        return self._request("ping")

    def get_extensions(self) -> list[dict[str, Any]]:
        body = self._request("getOpenSubsonicExtensions")
        return list(body.get("openSubsonicExtensions") or [])

    def get_album_list2(
        self,
        *,
        list_type: str = "alphabeticalByName",
        size: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        body = self._request("getAlbumList2", {"type": list_type, "size": size, "offset": offset})
        return list((body.get("albumList2") or {}).get("album") or [])

    def get_album(self, album_id: str) -> dict[str, Any]:
        return self._request("getAlbum", {"id": album_id}).get("album") or {}

    def get_song(self, song_id: str) -> dict[str, Any]:
        return self._request("getSong", {"id": song_id}).get("song") or {}

    def get_scan_status(self) -> dict[str, Any]:
        return self._request("getScanStatus").get("scanStatus") or {}

    def search3_page(
        self,
        query: str,
        *,
        song_count: int = 0,
        song_offset: int = 0,
        album_count: int = 0,
        album_offset: int = 0,
        artist_count: int = 0,
        artist_offset: int = 0,
    ) -> dict[str, Any]:
        """One page of ``search3``.

        An **empty query** returns the whole library page by page, ordered by id. That is the
        cheapest way to crawl: one request per 500 items instead of one per album.
        """
        body = self._request(
            "search3",
            {
                "query": query,
                "songCount": song_count,
                "songOffset": song_offset,
                "albumCount": album_count,
                "albumOffset": album_offset,
                "artistCount": artist_count,
                "artistOffset": artist_offset,
            },
        )
        return body.get("searchResult3") or {}

    def search3(
        self, query: str, *, song_count: int = 20, song_offset: int = 0
    ) -> list[dict[str, Any]]:
        page = self.search3_page(query, song_count=song_count, song_offset=song_offset)
        return list(page.get("song") or [])

    def scrobble(
        self,
        entries: Sequence[tuple[str, int]],
        *,
        submission: bool = True,
    ) -> None:
        """Send completed listens. ``entries`` are ``(song_id, played_at_epoch_seconds)``."""
        params: list[tuple[str, Any]] = []
        for song_id, played_at in entries:
            params.append(("id", song_id))
            params.append(("time", int(played_at) * 1000))
        if not submission:
            params.append(("submission", "false"))
        self._request("scrobble", params)
