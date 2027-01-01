"""Small ListenBrainz client: token validation and listen history paging."""

from __future__ import annotations

from typing import Any, Self, cast

import httpx

from .config import ListenBrainzConfig


class ListenBrainzError(Exception):
    pass


class ListenBrainzAuthError(ListenBrainzError):
    """The token was rejected."""


def _describe(response: httpx.Response) -> str:
    """A short, single-line excerpt of a response body, for diagnostics."""
    text = " ".join(response.text.split())
    return text[:160] if text else "empty body"


class ListenBrainzClient:
    def __init__(
        self,
        config: ListenBrainzConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        headers = {"User-Agent": "slb-adapter/0.1"}
        if config.token:
            headers["Authorization"] = f"Token {config.token.reveal()}"
        self._client = httpx.Client(
            base_url=config.url.rstrip("/"),
            timeout=20.0,
            transport=transport,
            headers=headers,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self._client.get(path, params=params)
        except httpx.HTTPError as exc:
            raise ListenBrainzError(f"{path}: {exc.__class__.__name__}") from None

        if response.status_code in (401, 403):
            raise ListenBrainzAuthError(
                f"{path}: token rejected (HTTP {response.status_code}: {_describe(response)})"
            )
        if response.status_code >= 400:
            raise ListenBrainzError(f"{path}: HTTP {response.status_code} ({_describe(response)})")

        try:
            payload = response.json()
        except ValueError:
            content_type = response.headers.get("content-type", "unknown")
            raise ListenBrainzError(
                f"{path}: non-JSON response (HTTP {response.status_code}, "
                f"content-type {content_type!r}, body starts {_describe(response)!r})"
            ) from None
        if not isinstance(payload, dict):
            raise ListenBrainzError(f"{path}: expected a JSON object")
        return cast(dict[str, Any], payload)

    def validate_token(self) -> str | None:
        """Return the user name the token belongs to, or raise."""
        if not self._config.token:
            raise ListenBrainzAuthError("no ListenBrainz token configured")
        payload = self._get("/1/validate-token")
        if not payload.get("valid"):
            raise ListenBrainzAuthError("ListenBrainz rejected the token")
        return payload.get("user_name") or None

    def get_listens(
        self,
        *,
        user: str | None = None,
        count: int = 100,
        max_ts: int | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return ``(listens, reported_count)`` for one page, newest first."""
        username = user or self._config.user
        if not username:
            raise ListenBrainzError("a ListenBrainz username is required")
        params: dict[str, Any] = {"count": count}
        if max_ts:
            params["max_ts"] = int(max_ts)

        payload = self._get(f"/1/user/{username}/listens", params=params)
        body = payload.get("payload") or {}
        listens = list(body.get("listens") or [])
        return listens, int(body.get("count") or len(listens))
