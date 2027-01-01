"""HTTP ingress: accept scrobbles as a ListenBrainz and/or Maloja server.

The endpoints intentionally implement the small surface Multi-Scrobbler and other scrobblers
use: token validation, scrobble submission, recent-history reads and Maloja server health.
Incoming listens are stored in the same SQLite ledger as the polling mode; delivery to
Subsonic happens asynchronously in ``slb serve``.
"""

from __future__ import annotations

import datetime
import hmac
import json
import logging
import re
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .config import Config
from .models import ListenRecord, parse_listen
from .sync import store_listens

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 2 * 1024 * 1024
MALOJA_VERSION = [3, 2, 0]
MALOJA_VERSION_STRING = "3.2.0"


class IngressRequestError(Exception):
    """The request body or parameters are malformed (HTTP 400)."""


@dataclass(slots=True)
class Response:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: tuple[tuple[str, str], ...] = ()


def json_response(status: int, payload: Mapping[str, Any]) -> Response:
    return Response(
        status=status,
        body=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=(("Cache-Control", "no-store"),),
    )


def _header(headers: Any, name: str) -> str | None:
    getter = getattr(headers, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except (AttributeError, TypeError):
            value = None
        if value is not None:
            return str(value)
    lowered = name.casefold()
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).casefold() == lowered:
                return str(value)
    return None


def _param_last(params: Mapping[str, Any], key: str) -> Any:
    value = params.get(key)
    if isinstance(value, list):
        return value[-1] if value else None
    return value


def _param_text(params: Mapping[str, Any], key: str) -> str | None:
    value = _param_last(params, key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise IngressRequestError(f"{key}: expected a string")
    text = value.strip()
    return text or None


def _param_strings(params: Mapping[str, Any], *keys: str) -> list[str]:
    values: list[str] = []
    for key in keys:
        raw = params.get(key)
        if raw is None:
            continue
        items = raw if isinstance(raw, list) else [raw]
        for item in items:
            nested = item if isinstance(item, list) else [item]
            for value in nested:
                if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                    raise IngressRequestError(f"{key}: expected a string or list of strings")
                text = str(value).strip()
                if text:
                    values.append(text)
    return values


def _param_int(params: Mapping[str, Any], key: str) -> int | None:
    value = _param_last(params, key)
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise IngressRequestError(f"{key}: expected an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise IngressRequestError(f"{key}: expected an integer")
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            try:
                parsed = float(text)
            except ValueError:
                raise IngressRequestError(f"{key}: expected an integer") from None
            if parsed.is_integer():
                return int(parsed)
    raise IngressRequestError(f"{key}: expected an integer")


def _query_first(query: Mapping[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    return values[0]


def _query_int(query: Mapping[str, list[str]], key: str) -> int | None:
    value = _query_first(query, key)
    if value is None or value == "":
        return None
    try:
        return int(value.strip())
    except ValueError:
        raise IngressRequestError(f"{key}: expected an integer") from None


def _maloja_day_bound(value: str | None, *, key: str, end: bool) -> int | None:
    """Parse the YYYY[/MM[/DD]] dates Maloja accepts for ``from`` and ``until``."""
    if value is None or not value.strip():
        return None
    parts = [part for part in re.split(r"[/-]", value.strip()) if part]
    try:
        numbers = [int(part) for part in parts]
        if len(numbers) == 1:
            day = datetime.date(numbers[0], 1, 1)
        elif len(numbers) == 2:
            day = datetime.date(numbers[0], numbers[1], 1)
        elif len(numbers) == 3:
            day = datetime.date(numbers[0], numbers[1], numbers[2])
        else:
            raise ValueError
    except ValueError:
        raise IngressRequestError(f"{key}: expected YYYY, YYYY/MM or YYYY/MM/DD") from None
    if end:
        day += datetime.timedelta(days=1)
    midnight = datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.UTC)
    return int(midnight.timestamp())


def _parse_maloja_params(
    body: bytes,
    content_type: str | None,
    query: Mapping[str, list[str]],
) -> dict[str, Any]:
    if not body:
        return {key: list(values) for key, values in query.items()}

    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type == "application/json" or (media_type == "" and body.lstrip().startswith(b"{")):
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise IngressRequestError("invalid JSON body") from None
        if not isinstance(data, dict):
            raise IngressRequestError("JSON body must be an object")
        merged: dict[str, Any] = {
            key: (values[0] if len(values) == 1 else list(values)) for key, values in query.items()
        }
        merged.update(data)
        return merged

    if media_type in {"", "application/x-www-form-urlencoded"}:
        try:
            form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError:
            raise IngressRequestError("form body is not valid UTF-8") from None
        merged_lists = {key: list(values) for key, values in query.items()}
        for key, values in form.items():
            merged_lists.setdefault(key, []).extend(values)
        return merged_lists

    raise IngressRequestError(f"unsupported content type {media_type!r}")


def raw_to_maloja(raw: Mapping[str, Any], listened_at: int) -> dict[str, Any]:
    """Convert a stored ListenBrainz-shaped listen into Maloja v3 scrobble shape."""
    metadata = raw.get("track_metadata") or {}
    info = metadata.get("additional_info") or {}

    raw_artists = info.get("artist_names")
    if isinstance(raw_artists, list) and raw_artists:
        artists = [str(item) for item in raw_artists if str(item).strip()]
    else:
        artist = metadata.get("artist_name")
        artists = [str(artist)] if artist else []

    track: dict[str, Any] = {
        "artists": artists,
        "title": str(metadata.get("track_name") or ""),
    }
    release = metadata.get("release_name")
    if release:
        raw_album_artists = info.get("release_artist_names")
        if isinstance(raw_album_artists, list) and raw_album_artists:
            album_artists = [str(item) for item in raw_album_artists if str(item).strip()]
        else:
            album_artists = artists
        track["album"] = {"name": str(release), "artists": album_artists}

    duration_ms = info.get("duration_ms")
    if (
        isinstance(duration_ms, (int, float))
        and not isinstance(duration_ms, bool)
        and duration_ms > 0
    ):
        track["length"] = round(duration_ms / 1000)
    else:
        duration = info.get("duration")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
            track["length"] = round(duration)

    item: dict[str, Any] = {"time": int(listened_at), "track": track}
    played = info.get("duration_played")
    if isinstance(played, (int, float)) and not isinstance(played, bool) and played > 0:
        item["duration"] = round(played)
    source = info.get("submission_client") or info.get("music_service") or "slb"
    item["origin"] = str(source)
    return item


class IngressApp:
    """Protocol router independent of the HTTP server, easy to test offline."""

    def __init__(
        self,
        config: Config,
        connection: sqlite3.Connection,
        *,
        lock: threading.Lock | None = None,
        notify: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        self._conn = connection
        self._lock = lock or threading.Lock()
        self._notify = notify or (lambda: None)
        self._token = config.ingress.token.reveal() if config.ingress.token else ""
        self._protocol = config.ingress.protocol
        self._username = config.ingress.username or "slb"
        self._history_limit = config.ingress.history_limit
        self._log_only = config.adapter.log_only

    def _log_only_records(self, protocol: str, records: Iterable[ListenRecord]) -> None:
        if not self._log_only:
            return
        for record in records:
            album = f" (album {record.album})" if record.album else ""
            sources = ", ".join(record.sources) or "unknown"
            logger.info(
                "log-only %s scrobble: %s - %s%s at %s [source: %s]",
                protocol,
                record.artist or "?",
                record.title,
                album,
                record.listened_at,
                sources,
            )

    def _enabled(self, protocol: str) -> bool:
        return self._protocol in {protocol, "both"}

    def _token_ok(self, candidate: str | None) -> bool:
        if not self._token or not candidate:
            return False
        return hmac.compare_digest(candidate, self._token)

    def _lb_authorized(self, headers: Any) -> bool:
        raw = _header(headers, "Authorization") or ""
        scheme, _, token = raw.strip().partition(" ")
        if scheme.casefold() not in {"token", "bearer"}:
            return False
        return self._token_ok(token.strip())

    def _maloja_key(self, params: Mapping[str, Any], headers: Any) -> str | None:
        key = _param_last(params, "key")
        if key is not None:
            return str(key)
        raw = _header(headers, "Authorization") or ""
        scheme, _, token = raw.strip().partition(" ")
        if scheme.casefold() == "bearer":
            return token.strip()
        return None

    def handle(
        self,
        method: str,
        target: str,
        headers: Any,
        body: bytes = b"",
    ) -> Response:
        parsed = urlsplit(target)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)

        if method == "GET" and path == "/healthz":
            return json_response(
                200,
                {"ok": True, "mode": "serve", "protocol": self._protocol},
            )

        if path == "/1" or path.startswith("/1/"):
            if not self._enabled("listenbrainz"):
                return json_response(404, {"code": 404, "error": "not found"})
            try:
                return self._handle_listenbrainz(method, path, query, headers, body)
            except IngressRequestError as exc:
                return json_response(400, {"code": 400, "error": str(exc)})
            except Exception:
                logger.exception("ListenBrainz ingress request failed")
                return json_response(500, {"code": 500, "error": "internal server error"})

        if path.startswith("/apis/"):
            if not self._enabled("maloja"):
                return json_response(
                    404,
                    {
                        "status": "error",
                        "error": {"type": "not_found", "desc": "Unknown endpoint"},
                    },
                )
            try:
                return self._handle_maloja(method, path, query, headers, body)
            except IngressRequestError as exc:
                return json_response(
                    400,
                    {
                        "status": "error",
                        "error": {"type": "request", "desc": str(exc)},
                    },
                )
            except Exception:
                logger.exception("Maloja ingress request failed")
                return json_response(
                    500,
                    {
                        "status": "error",
                        "error": {"type": "internal", "desc": "Internal server error"},
                    },
                )

        return json_response(404, {"error": "not found"})

    # -- ListenBrainz emulation ------------------------------------------------

    def _handle_listenbrainz(
        self,
        method: str,
        path: str,
        query: Mapping[str, list[str]],
        headers: Any,
        body: bytes,
    ) -> Response:
        if path == "/1/submit-listens":
            if method != "POST":
                return json_response(405, {"code": 405, "error": "method not allowed"})
            return self._lb_submit(headers, body)
        if path == "/1/validate-token":
            if method != "GET":
                return json_response(405, {"code": 405, "error": "method not allowed"})
            if not self._lb_authorized(headers):
                return json_response(401, {"code": 401, "error": "Invalid authorization token."})
            return json_response(
                200,
                {
                    "code": 200,
                    "message": "Token valid.",
                    "valid": True,
                    "user_name": self._username,
                },
            )

        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "1" and parts[2] == "user" and parts[4] == "listens":
            if method != "GET":
                return json_response(405, {"code": 405, "error": "method not allowed"})
            if not self._lb_authorized(headers):
                return json_response(401, {"code": 401, "error": "Invalid authorization token."})
            username = unquote(parts[3])
            return self._lb_listens(username, query)
        if len(parts) == 5 and parts[1] == "1" and parts[2] == "user" and parts[4] == "playing-now":
            if not self._lb_authorized(headers):
                return json_response(401, {"code": 401, "error": "Invalid authorization token."})
            return json_response(
                200,
                {
                    "payload": {
                        "listens": [],
                        "count": 0,
                        "playing_now": True,
                        "user_id": unquote(parts[3]),
                    }
                },
            )
        if (
            len(parts) == 5
            and parts[1] == "1"
            and parts[2] == "user"
            and parts[4] == "listen-count"
        ):
            if not self._lb_authorized(headers):
                return json_response(401, {"code": 401, "error": "Invalid authorization token."})
            with self._lock:
                row = self._conn.execute("SELECT COUNT(*) AS n FROM listens").fetchone()
            return json_response(200, {"payload": {"count": int(row["n"]) if row else 0}})

        return json_response(404, {"code": 404, "error": "not found"})

    def _lb_submit(self, headers: Any, body: bytes) -> Response:
        if not self._lb_authorized(headers):
            return json_response(401, {"code": 401, "error": "Invalid authorization token."})
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise IngressRequestError("invalid JSON body") from None
        if not isinstance(data, dict):
            raise IngressRequestError("body must be a JSON object")

        listen_type = data.get("listen_type")
        if listen_type not in {"single", "import", "playing_now"}:
            raise IngressRequestError("listen_type must be one of single, import, playing_now")
        payload = data.get("payload")
        if not isinstance(payload, list) or not payload:
            raise IngressRequestError("payload must be a non-empty array")

        if listen_type == "playing_now":
            return json_response(200, {"status": "ok"})

        for index, entry in enumerate(payload):
            if not isinstance(entry, dict):
                raise IngressRequestError(f"payload[{index}]: expected an object")
            metadata = entry.get("track_metadata")
            if not isinstance(metadata, dict):
                raise IngressRequestError(f"payload[{index}]: track_metadata must be an object")
            title = metadata.get("track_name")
            if not isinstance(title, str) or not title.strip():
                raise IngressRequestError(f"payload[{index}]: track_name is required")
            artist = metadata.get("artist_name")
            if artist is not None and not isinstance(artist, str):
                raise IngressRequestError(f"payload[{index}]: artist_name must be a string")
            listened_at = entry.get("listened_at")
            if isinstance(listened_at, bool) or not isinstance(listened_at, int):
                raise IngressRequestError(f"payload[{index}]: listened_at must be an integer")
            info = metadata.get("additional_info")
            if info is not None and not isinstance(info, dict):
                raise IngressRequestError(f"payload[{index}]: additional_info must be an object")
            mapping = metadata.get("mbid_mapping")
            if mapping is not None and not isinstance(mapping, dict):
                raise IngressRequestError(f"payload[{index}]: mbid_mapping must be an object")

        records = [record for record in (parse_listen(item) for item in payload) if record]
        with self._lock:
            stored = store_listens(self._conn, records)
        self._log_only_records("listenbrainz", records)
        self._notify()
        logger.info(
            "ingress listenbrainz: accepted %d listen(s), %d new",
            len(records),
            stored,
        )
        return json_response(200, {"status": "ok"})

    def _lb_listens(self, username: str, query: Mapping[str, list[str]]) -> Response:
        count_value = _query_int(query, "count")
        count = 25 if count_value is None else count_value
        if count <= 0:
            raise IngressRequestError("count must be positive")
        count = min(count, 1000)
        max_ts = _query_int(query, "max_ts")
        min_ts = _query_int(query, "min_ts")
        if self._history_limit <= 0:
            return json_response(
                200,
                {
                    "payload": {
                        "count": 0,
                        "listens": [],
                        "latest_listen_ts": 0,
                        "oldest_listen_ts": 0,
                        "user_id": username,
                    }
                },
            )
        count = min(count, self._history_limit)

        clauses: list[str] = []
        values: list[Any] = []
        if max_ts is not None:
            clauses.append("listened_at < ?")
            values.append(max_ts)
        if min_ts is not None:
            clauses.append("listened_at > ?")
            values.append(min_ts)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(count)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT listened_at, raw FROM listens {where} "
                "ORDER BY listened_at DESC, id DESC LIMIT ?",
                values,
            ).fetchall()

        listens: list[dict[str, Any]] = []
        timestamps: list[int] = []
        for row in rows:
            try:
                raw = json.loads(row["raw"])
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            listens.append(raw)
            timestamps.append(int(row["listened_at"]))
        return json_response(
            200,
            {
                "payload": {
                    "count": len(listens),
                    "listens": listens,
                    "latest_listen_ts": max(timestamps) if timestamps else 0,
                    "oldest_listen_ts": min(timestamps) if timestamps else 0,
                    "user_id": username,
                }
            },
        )

    # -- Maloja emulation ------------------------------------------------------

    def _handle_maloja(
        self,
        method: str,
        path: str,
        query: Mapping[str, list[str]],
        headers: Any,
        body: bytes,
    ) -> Response:
        if path == "/apis/mlj_1/serverinfo":
            if method != "GET":
                return self._maloja_error(405, "method", "Method not allowed")
            return json_response(
                200,
                {
                    "name": "slb",
                    "version": MALOJA_VERSION,
                    "versionstring": MALOJA_VERSION_STRING,
                    "db_status": {
                        "healthy": True,
                        "rebuildinprogress": False,
                        "complete": True,
                    },
                },
            )
        if path == "/apis/mlj_1/test":
            if method != "GET":
                return self._maloja_error(405, "method", "Method not allowed")
            params = _parse_maloja_params(b"", None, query)
            if not self._token_ok(self._maloja_key(params, headers)):
                return self._maloja_error(401, "auth", "Invalid API key")
            return json_response(200, {"status": "ok"})
        if path == "/apis/mlj_1/newscrobble":
            if method != "POST":
                return self._maloja_error(405, "method", "Method not allowed")
            return self._maloja_newscrobble(query, headers, body)
        if path == "/apis/mlj_1/scrobbles":
            if method != "GET":
                return self._maloja_error(405, "method", "Method not allowed")
            return self._maloja_scrobbles(query)
        return self._maloja_error(404, "not_found", "Unknown endpoint")

    @staticmethod
    def _maloja_error(status: int, kind: str, desc: str) -> Response:
        return json_response(
            status,
            {"status": "failure", "error": {"type": kind, "desc": desc}},
        )

    def _maloja_newscrobble(
        self,
        query: Mapping[str, list[str]],
        headers: Any,
        body: bytes,
    ) -> Response:
        params = _parse_maloja_params(body, _header(headers, "Content-Type"), query)
        if not self._token_ok(self._maloja_key(params, headers)):
            return self._maloja_error(401, "auth", "Invalid API key")

        title = _param_text(params, "title")
        if not title:
            raise IngressRequestError("title is required")
        artists = _param_strings(params, "artists", "artist")
        if not artists:
            raise IngressRequestError("at least one artist is required")
        album = _param_text(params, "album")
        album_artists = _param_strings(params, "albumartists", "albumartist")
        length = _param_int(params, "length")
        duration = _param_int(params, "duration")
        submitted_time = _param_int(params, "time")
        listened_at = submitted_time if submitted_time is not None else int(time.time())
        if listened_at < 0:
            raise IngressRequestError("time must not be negative")
        if length is not None and length < 0:
            raise IngressRequestError("length must not be negative")
        if duration is not None and duration < 0:
            raise IngressRequestError("duration must not be negative")

        info: dict[str, Any] = {
            "submission_client": "maloja",
            "artist_names": artists,
        }
        if album_artists:
            info["release_artist_names"] = album_artists
        if length is not None and length > 0:
            info["duration_ms"] = length * 1000
        if duration is not None and duration > 0:
            info["duration_played"] = duration

        metadata: dict[str, Any] = {
            "artist_name": ", ".join(artists),
            "track_name": title,
            "additional_info": info,
        }
        if album:
            metadata["release_name"] = album
        raw = {"listened_at": listened_at, "track_metadata": metadata}
        record = parse_listen(raw)
        if record is None:  # pragma: no cover - validated above
            raise IngressRequestError("invalid scrobble")
        with self._lock:
            stored = store_listens(self._conn, [record])
        self._log_only_records("maloja", [record])
        self._notify()
        logger.info("ingress maloja: accepted scrobble %r, %d new", title, stored)

        track: dict[str, Any] = {"artists": artists, "title": title}
        if album:
            track["album"] = {
                "name": album,
                "artists": album_artists or artists,
            }
        return json_response(
            200,
            {
                "status": "success",
                "track": track,
                "desc": f"Scrobbled {title} by {', '.join(artists)}",
            },
        )

    def _maloja_scrobbles(self, query: Mapping[str, list[str]]) -> Response:
        perpage = _query_int(query, "perpage")
        perpage = 1000 if perpage is None else perpage
        if perpage <= 0:
            raise IngressRequestError("perpage must be positive")
        perpage = min(perpage, 1000)
        page = _query_int(query, "page")
        page = 0 if page is None else page
        if page < 0:
            raise IngressRequestError("page must not be negative")

        from_value = next(
            (query[key][0] for key in ("from", "since", "start") if query.get(key)),
            None,
        )
        until_value = next(
            (query[key][0] for key in ("until", "to", "end") if query.get(key)),
            None,
        )
        from_ts = _maloja_day_bound(from_value, key="from", end=False)
        until_ts = _maloja_day_bound(until_value, key="until", end=True)

        if self._history_limit <= 0:
            return json_response(
                200,
                {
                    "status": "success",
                    "list": [],
                    "pagination": {
                        "next_page": None,
                        "prev_page": None,
                        "page": page,
                        "perpage": perpage,
                    },
                },
            )

        clauses: list[str] = []
        values: list[Any] = []
        if from_ts is not None:
            clauses.append("listened_at >= ?")
            values.append(from_ts)
        if until_ts is not None:
            clauses.append("listened_at < ?")
            values.append(until_ts)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.append(self._history_limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT listened_at, raw FROM listens {where} "
                "ORDER BY listened_at DESC, id DESC LIMIT ?",
                values,
            ).fetchall()

        start = page * perpage
        selected = rows[start : start + perpage]
        more = start + perpage < len(rows)
        scrobbles: list[dict[str, Any]] = []
        for row in selected:
            try:
                raw = json.loads(row["raw"])
            except (TypeError, ValueError):
                continue
            if isinstance(raw, dict):
                scrobbles.append(raw_to_maloja(raw, int(row["listened_at"])))
        return json_response(
            200,
            {
                "status": "success",
                "list": scrobbles,
                "pagination": {
                    "next_page": str(page + 1) if more else None,
                    "prev_page": str(page - 1) if page > 0 else None,
                    "page": page,
                    "perpage": perpage,
                },
            },
        )


class _IngressRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "slb-ingress"

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        app: IngressApp = self.server.app  # type: ignore[attr-defined]
        length_header = self.headers.get("Content-Length")
        try:
            length = 0 if length_header is None else int(length_header)
            if length < 0:
                raise ValueError
        except ValueError:
            self.close_connection = True
            self._write(json_response(400, {"error": "invalid Content-Length"}))
            return

        if length > MAX_BODY_BYTES:
            self.close_connection = True
            self._write(json_response(413, {"error": "request body too large"}))
            return

        body = self.rfile.read(length) if length else b""
        response = app.handle(method, self.path, self.headers, body)
        self._write(response)

    def _write(self, response: Response) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        for name, value in response.headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(response.body)))
        self.end_headers()
        if response.body:
            self.wfile.write(response.body)

    def log_message(self, format: str, *args: object) -> None:
        # Never log request lines: Maloja clients put their API key in the query string.
        return


class IngressHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], app: IngressApp) -> None:
        self.app = app
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, _IngressRequestHandler)
