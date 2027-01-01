from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from slb.config import ListenBrainzConfig, Secret
from slb.listenbrainz import ListenBrainzClient, ListenBrainzError


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> ListenBrainzClient:
    config = ListenBrainzConfig(token=Secret("token-value"))
    return ListenBrainzClient(config, transport=httpx.MockTransport(handler))


def test_validate_token_sends_bearer_header_and_returns_user() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Token token-value"
        return httpx.Response(200, json={"valid": True, "user_name": "gio"})

    with make_client(handler) as client:
        assert client.validate_token() == "gio"


def test_non_json_response_is_diagnosed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html>blocked by proxy</html>",
            headers={"content-type": "text/html"},
        )

    with make_client(handler) as client, pytest.raises(ListenBrainzError) as excinfo:
        client.validate_token()

    message = str(excinfo.value)
    assert "HTTP 200" in message
    assert "text/html" in message
    assert "blocked by proxy" in message


def test_get_listens_passes_paging_parameters() -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["max_ts"] = request.url.params.get("max_ts")
        seen["count"] = request.url.params.get("count")
        assert request.url.path == "/1/user/gio/listens"
        return httpx.Response(200, json={"payload": {"count": 1, "listens": [{"listened_at": 1}]}})

    with make_client(handler) as client:
        listens, count = client.get_listens(user="gio", count=5, max_ts=1234)

    assert count == 1
    assert len(listens) == 1
    assert seen == {"max_ts": "1234", "count": "5"}
