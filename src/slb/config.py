"""Configuration loading, validation and redaction.

Precedence: CLI flags > environment > TOML file > defaults.
"""

from __future__ import annotations

import datetime
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CLIENT_NAME = "slb-adapter"
DEFAULT_API_VERSION = "1.16.0"
DEFAULT_STATE_DIR = "data"
DEFAULT_INGRESS_LISTEN = "127.0.0.1:9078"
DEFAULT_INGRESS_USERNAME = "slb"
DEFAULT_INGRESS_HISTORY_LIMIT = 5
INGRESS_PROTOCOLS = frozenset({"listenbrainz", "maloja", "both"})

# Defaults implied by a server flavour. Only applied when the matching setting is absent from
# the configuration; an explicit value (including an empty list) always wins.
FLAVOUR_DEFAULTS: dict[str, dict[str, list[str]]] = {
    "lms": {"exclude_sources": ["LMS"]},
    "navidrome": {"exclude_sources": ["navidrome"]},
}
KNOWN_FLAVOURS = frozenset(FLAVOUR_DEFAULTS)
DEFAULT_CONFIG_CANDIDATES = (
    Path("/data/config.toml"),
    Path("config.toml"),
    Path.home() / ".config" / "slb" / "config.toml",
)

_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(ms|[smhdw]?)$", re.IGNORECASE)
_DURATION_UNITS = {
    "ms": 0.001,
    "": 1,
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
}


class ConfigError(Exception):
    """A configuration file or value could not be interpreted."""


class Secret:
    """A string that never renders itself."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Secret) and other._value == self._value

    def __hash__(self) -> int:
        return hash(self._value)

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__


def parse_seconds(value: Any, *, field_name: str = "duration") -> float:
    """Parse a duration into fractional seconds, including millisecond suffixes."""
    if isinstance(value, bool):
        raise ConfigError(f"{field_name}: expected a duration, got a boolean")
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        raise ConfigError(f"{field_name}: expected a duration string, got {type(value).__name__}")

    match = _DURATION_RE.match(value.strip())
    if not match:
        raise ConfigError(
            f"{field_name}: cannot parse duration {value!r} (use e.g. 10ms, 30s, 5m, 12h, 7d)"
        )
    number, unit = match.groups()
    return float(number) * _DURATION_UNITS[(unit or "").lower()]


def parse_duration(value: Any, *, field_name: str = "duration") -> int:
    """Parse ``300``, ``"5m"``, ``"168h"`` into whole seconds."""
    return int(parse_seconds(value, field_name=field_name))


def parse_bool(value: Any, *, field_name: str = "flag") -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"{field_name}: expected a boolean, got {value!r}")


def normalise_rest_url(url: str, *, field_name: str = "server url") -> str:
    """Accept ``https://host``, ``https://host/``, ``https://host/rest`` or a proxy subpath."""
    cleaned = url.strip().rstrip("/")
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        raise ConfigError(f"{field_name}: must start with http:// or https:// (got {url!r})")
    if not cleaned.lower().endswith("/rest"):
        cleaned += "/rest"
    return cleaned


def parse_listen_address(value: Any, *, field_name: str = "ingress.listen") -> tuple[str, int]:
    """Parse ``host:port`` (with ``[ipv6]:port`` support) or a bare port number."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field_name}: expected host:port (got {value!r})")
    text = value.strip()
    if text.isdigit():
        host, port_text = "127.0.0.1", text
    elif text.startswith("["):
        host, sep, port_text = text[1:].partition("]:")
        if not sep or not host:
            raise ConfigError(f"{field_name}: expected [host]:port (got {value!r})")
    else:
        if ":" not in text:
            raise ConfigError(f"{field_name}: expected host:port (got {value!r})")
        host, port_text = text.rsplit(":", 1)
        if not host:
            raise ConfigError(f"{field_name}: host is required (got {value!r})")

    try:
        port = int(port_text)
    except ValueError:
        raise ConfigError(f"{field_name}: port must be an integer (got {value!r})") from None
    if not 1 <= port <= 65535:
        raise ConfigError(f"{field_name}: port must be between 1 and 65535 (got {port})")
    return host, port


@dataclass(frozen=True, slots=True)
class BackfillPolicy:
    """How much ListenBrainz history to import, once."""

    mode: str  # "none" | "latest" | "all" | "since"
    limit: int | None = None
    since: int | None = None

    def __str__(self) -> str:
        if self.mode == "latest":
            return f"latest:{self.limit}"
        if self.mode == "since" and self.since is not None:
            return datetime.datetime.fromtimestamp(self.since, tz=datetime.UTC).strftime(
                "since %Y-%m-%d"
            )
        return self.mode


def parse_backfill(value: str) -> BackfillPolicy:
    """``none``, ``all``, ``latest[:N]``, a bare number, or an ISO date."""
    text = value.strip().lower()

    if text in {"none", "off", "no"}:
        return BackfillPolicy("none")
    if text in {"all", "everything"}:
        return BackfillPolicy("all")

    if text.startswith("latest"):
        _, _, raw = text.partition(":")
        limit = int(raw) if raw else 100
        if limit <= 0:
            raise ConfigError(f"backfill: latest needs a positive count, got {value!r}")
        return BackfillPolicy("latest", limit=limit)

    if text.isdigit():
        limit = int(text)
        if limit <= 0:
            raise ConfigError(f"backfill: expected a positive count, got {value!r}")
        return BackfillPolicy("latest", limit=limit)

    try:
        parsed = datetime.date.fromisoformat(text)
    except ValueError:
        raise ConfigError(
            f"backfill: expected none, all, latest, latest:N, N or YYYY-MM-DD (got {value!r})"
        ) from None

    midnight = datetime.datetime.combine(parsed, datetime.time.min, tzinfo=datetime.UTC)
    return BackfillPolicy("since", since=int(midnight.timestamp()))


@dataclass(slots=True)
class ListenBrainzConfig:
    token: Secret | None = None
    url: str = "https://api.listenbrainz.org"
    user: str | None = None
    poll_interval: int = 300
    overlap: int = 600
    backfill: str = "latest:100"

    @property
    def backfill_policy(self) -> BackfillPolicy:
        return parse_backfill(self.backfill)


@dataclass(slots=True)
class AdapterConfig:
    batch_size: int = 50
    max_attempts: int = 12
    rate_limit: float = 5.0
    # Small pause per indexed row, giving the music server time to breathe during playback.
    yield_time: float = 0.01
    # Match and log listens, record deliveries as "logged", never call Subsonic scrobble.
    log_only: bool = False
    # Skip crawling/indexing; resolve each listen with search3 queries and preserve any
    # existing library index untouched.
    search_only: bool = False


@dataclass(slots=True)
class IngressConfig:
    """Settings for ``slb serve``: emulate a scrobble-receiving server."""

    listen: str = DEFAULT_INGRESS_LISTEN
    # listenbrainz | maloja | both
    protocol: str = "listenbrainz"
    token: Secret | None = None
    username: str = DEFAULT_INGRESS_USERNAME
    # Maximum recent listens returned by the history endpoints; 0 disables history.
    history_limit: int = DEFAULT_INGRESS_HISTORY_LIMIT


@dataclass(slots=True)
class ServerConfig:
    name: str
    url: str
    enabled: bool = True
    auth: str = "apikey"
    api_key: Secret | None = None
    username: str | None = None
    password: Secret | None = None
    client_name: str = DEFAULT_CLIENT_NAME
    api_version: str = DEFAULT_API_VERSION
    verify_tls: bool = True
    timeout: float = 15.0
    scan_poll_interval: int = 600
    incremental_interval: int = 3600
    crawl_interval: int = 604800
    # Optional explicit flavour override ("lms", "navidrome", ...). When absent, the flavour
    # advertised by the server's response root is used. Unknown values fall back to generic
    # Subsonic with a warning.
    kind: str | None = None
    # Optional listenbrainz-proxy base URL in front of this server's ListenBrainz endpoint
    # (https://github.com/GioF71/listenbrainz-proxy); probed at /healthz by `slb doctor` and
    # compared with exclude_sources.
    proxy_url: str | None = None
    # Sources whose listens must not be written to this server, case-insensitive. Matched
    # against submission_client, music_service, listening_from and media_player. ``None`` means
    # "not configured" (a flavour default may apply); an empty list disables exclusions.
    exclude_sources: list[str] | None = None

    @property
    def rest_url(self) -> str:
        return normalise_rest_url(self.url, field_name=f"server {self.name!r} url")

    def resolve_flavour(
        self,
        *,
        detected_type: str | None = None,
        server_version: str | None = None,
        open_subsonic: bool | None = None,
    ) -> ResolvedFlavour:
        return resolve_flavour(
            self,
            detected_type=detected_type,
            server_version=server_version,
            open_subsonic=open_subsonic,
        )


@dataclass(slots=True)
class ResolvedFlavour:
    """What the adapter inferred about a server, and where each value came from."""

    detected_type: str | None = None
    server_version: str | None = None
    open_subsonic: bool | None = None
    # Normalised known flavour, or None for generic Subsonic.
    kind: str | None = None
    # "config" (explicit kind), "detected" (response root) or "none".
    kind_source: str = "none"
    explicit_kind: str | None = None
    exclude_sources: list[str] = field(default_factory=list)
    exclude_sources_derived: bool = False
    warnings: list[str] = field(default_factory=list)


def normalise_kind(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    return text or None


def resolve_flavour(
    server: ServerConfig,
    *,
    detected_type: str | None = None,
    server_version: str | None = None,
    open_subsonic: bool | None = None,
) -> ResolvedFlavour:
    explicit = normalise_kind(server.kind)
    detected = normalise_kind(detected_type)
    result = ResolvedFlavour(
        detected_type=detected_type or None,
        server_version=server_version or None,
        open_subsonic=open_subsonic,
        explicit_kind=explicit,
    )

    if explicit:
        result.kind_source = "config"
        if explicit in KNOWN_FLAVOURS:
            result.kind = explicit
        else:
            result.warnings.append(
                f"server {server.name!r}: unknown kind {server.kind!r}; "
                "using generic Subsonic defaults"
            )
    elif detected and detected in KNOWN_FLAVOURS:
        result.kind = detected
        result.kind_source = "detected"

    if server.exclude_sources is not None:
        result.exclude_sources = list(server.exclude_sources)
    elif result.kind is not None:
        result.exclude_sources = list(FLAVOUR_DEFAULTS[result.kind]["exclude_sources"])
        result.exclude_sources_derived = True

    return result


@dataclass(slots=True)
class Config:
    state_dir: Path = field(default_factory=lambda: Path(DEFAULT_STATE_DIR))
    log_level: str = "INFO"
    config_path: Path | None = None
    listenbrainz: ListenBrainzConfig = field(default_factory=ListenBrainzConfig)
    ingress: IngressConfig = field(default_factory=IngressConfig)
    adapter: AdapterConfig = field(default_factory=AdapterConfig)
    servers: list[ServerConfig] = field(default_factory=list)

    @property
    def db_path(self) -> Path:
        return self.state_dir / "slb.sqlite3"

    @property
    def enabled_servers(self) -> list[ServerConfig]:
        return [server for server in self.servers if server.enabled]

    def _validate_common(self) -> list[str]:
        problems: list[str] = []

        if self.listenbrainz.poll_interval <= 0:
            problems.append("listenbrainz.poll_interval must be positive")
        if self.listenbrainz.overlap < 0:
            problems.append("listenbrainz.overlap must not be negative")
        try:
            _ = self.listenbrainz.backfill_policy  # validation only
        except ConfigError as exc:
            problems.append(str(exc))

        if self.ingress.protocol not in INGRESS_PROTOCOLS:
            problems.append(
                "ingress.protocol must be one of listenbrainz, maloja, both "
                f"(got {self.ingress.protocol!r})"
            )
        try:
            parse_listen_address(self.ingress.listen)  # validation only
        except ConfigError as exc:
            problems.append(str(exc))
        if not self.ingress.username:
            problems.append("ingress.username must not be empty")
        if self.ingress.history_limit < 0:
            problems.append("ingress.history_limit must not be negative")

        if not self.servers:
            problems.append(
                "at least one server is required (add a [[server]] block, or set SUBSONIC_URL "
                "and SUBSONIC_API_KEY)"
            )
        elif not self.enabled_servers:
            problems.append("at least one server must be enabled")

        seen: set[str] = set()
        for server in self.servers:
            label = server.name or "<unnamed>"
            if not server.name:
                problems.append("server: name is required")
            elif server.name in seen:
                problems.append(f"server {label!r}: duplicate name")
            seen.add(server.name)

            if not server.enabled:
                continue

            try:
                _ = server.rest_url  # validation only
            except ConfigError as exc:
                problems.append(str(exc))

            if server.proxy_url and not re.match(r"^https?://", server.proxy_url, re.IGNORECASE):
                problems.append(
                    f"server {label!r}: proxy_url must start with http:// or https:// "
                    f"(got {server.proxy_url!r})"
                )

            if server.auth not in {"apikey", "token", "password"}:
                problems.append(
                    f"server {label!r}: auth must be one of apikey, token, password "
                    f"(got {server.auth!r})"
                )
            elif server.auth == "apikey" and not server.api_key:
                problems.append(f"server {label!r}: api_key is required for auth='apikey'")
            elif server.auth == "token":
                if not server.username:
                    problems.append(f"server {label!r}: username is required for auth='token'")
                if not server.api_key:
                    problems.append(f"server {label!r}: api_key is required for auth='token'")
            elif server.auth == "password":
                if not server.username:
                    problems.append(f"server {label!r}: username is required for auth='password'")
                if not server.password:
                    problems.append(f"server {label!r}: password is required for auth='password'")

            if server.timeout <= 0:
                problems.append(f"server {label!r}: timeout must be positive")

        if self.adapter.batch_size <= 0:
            problems.append("adapter.batch_size must be positive")
        if self.adapter.rate_limit <= 0:
            problems.append("adapter.rate_limit must be positive")
        if self.adapter.yield_time < 0:
            problems.append("adapter.yield_time must not be negative")

        return problems

    def validate_poll(self) -> list[str]:
        """Problems that prevent poll commands (``sync``/``run``) from working."""
        problems = self._validate_common()
        if not self.listenbrainz.token:
            problems.insert(
                0,
                "listenbrainz: token is required (set LISTENBRAINZ_TOKEN, "
                "listenbrainz.token_file, or listenbrainz.token)",
            )
        return problems

    def validate_serve(self) -> list[str]:
        """Problems that prevent ``slb serve`` from working."""
        problems = self._validate_common()
        if not self.ingress.token:
            problems.insert(
                0,
                "ingress: token is required (set INGRESS_TOKEN, ingress.token_file, "
                "or ingress.token)",
            )
        return problems

    def validate(self) -> list[str]:
        """Common validation plus requiring at least one configured input."""
        problems = self._validate_common()
        if not self.listenbrainz.token and not self.ingress.token:
            problems.insert(
                0,
                "listenbrainz: token is required for poll (set LISTENBRAINZ_TOKEN or "
                "listenbrainz.token) or ingress: token is required for serve "
                "(set INGRESS_TOKEN or ingress.token)",
            )
        return problems

    def describe(self) -> dict[str, Any]:
        """Effective configuration with every secret redacted."""

        def secret(value: Secret | None) -> str:
            return "***" if value else ""

        return {
            "config_path": str(self.config_path) if self.config_path else None,
            "state_dir": str(self.state_dir),
            "log_level": self.log_level,
            "listenbrainz": {
                "url": self.listenbrainz.url,
                "user": self.listenbrainz.user or "",
                "token": secret(self.listenbrainz.token),
                "poll_interval": self.listenbrainz.poll_interval,
                "overlap": self.listenbrainz.overlap,
                "backfill": self.listenbrainz.backfill,
            },
            "ingress": {
                "listen": self.ingress.listen,
                "protocol": self.ingress.protocol,
                "token": secret(self.ingress.token),
                "username": self.ingress.username,
                "history_limit": self.ingress.history_limit,
            },
            "adapter": {
                "batch_size": self.adapter.batch_size,
                "max_attempts": self.adapter.max_attempts,
                "rate_limit": self.adapter.rate_limit,
                "yield_time": self.adapter.yield_time,
                "log_only": self.adapter.log_only,
                "search_only": self.adapter.search_only,
            },
            "servers": [
                {
                    "name": server.name,
                    "url": str(server.url),
                    "enabled": server.enabled,
                    "rest_url": server.rest_url,
                    "auth": server.auth,
                    "api_key": secret(server.api_key),
                    "username": server.username or "",
                    "password": secret(server.password),
                    "client_name": server.client_name,
                    "api_version": server.api_version,
                    "verify_tls": server.verify_tls,
                    "timeout": server.timeout,
                    "scan_poll_interval": server.scan_poll_interval,
                    "incremental_interval": server.incremental_interval,
                    "crawl_interval": server.crawl_interval,
                    "kind": server.kind or "",
                    "proxy_url": server.proxy_url or "",
                    # None means "not configured"; the flavour default may apply at runtime.
                    "exclude_sources": (
                        list(server.exclude_sources) if server.exclude_sources is not None else None
                    ),
                }
                for server in self.servers
            ],
        }


def _read_secret(
    section: Mapping[str, Any],
    env: Mapping[str, str] | None,
    key: str,
    env_name: str | None = None,
) -> Secret | None:
    """Environment wins over a file reference, which wins over an inline value."""
    from_env = env.get(env_name) if env and env_name else None
    if from_env:
        return Secret(from_env)

    file_key = f"{key}_file"
    file_value = section.get(file_key)
    if file_value:
        path = Path(str(file_value))
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"cannot read {file_key} {path}: {exc}") from exc
        return Secret(text) if text else None

    inline = section.get(key)
    return Secret(str(inline)) if inline else None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc


def find_config_path(env: Mapping[str, str]) -> Path | None:
    explicit = env.get("SLB_CONFIG")
    if explicit:
        return Path(explicit)
    for candidate in DEFAULT_CONFIG_CANDIDATES:
        try:
            if candidate.is_file():
                return candidate
        except OSError:  # pragma: no cover - unreadable home directories
            continue
    return None


def _server_from(item: Mapping[str, Any], index: int) -> ServerConfig:
    name = str(item.get("name") or f"server{index + 1}")
    label = f"server {name!r}"

    url = item.get("url")
    if not url:
        raise ConfigError(f"{label}: url is required")

    return ServerConfig(
        name=name,
        url=str(url),
        enabled=parse_bool(item.get("enabled", True), field_name=f"{label}.enabled"),
        auth=str(item.get("auth") or "apikey").lower(),
        api_key=_read_secret(item, None, "api_key"),
        username=str(item["username"]) if item.get("username") else None,
        password=_read_secret(item, None, "password"),
        client_name=str(item.get("client_name") or DEFAULT_CLIENT_NAME),
        api_version=str(item.get("api_version") or DEFAULT_API_VERSION),
        verify_tls=parse_bool(item.get("verify_tls", True), field_name=f"{label}.verify_tls"),
        timeout=float(parse_duration(item.get("timeout", 15), field_name=f"{label}.timeout")),
        scan_poll_interval=parse_duration(
            item.get("scan_poll_interval", "10m"), field_name=f"{label}.scan_poll_interval"
        ),
        incremental_interval=parse_duration(
            item.get("incremental_interval", "1h"), field_name=f"{label}.incremental_interval"
        ),
        crawl_interval=parse_duration(
            item.get("crawl_interval", "168h"), field_name=f"{label}.crawl_interval"
        ),
        kind=normalise_kind(item.get("kind")),
        proxy_url=(
            str(item["proxy_url"]).strip().rstrip("/")
            if item.get("proxy_url") and str(item["proxy_url"]).strip()
            else None
        ),
        exclude_sources=(
            _source_list(item["exclude_sources"]) if "exclude_sources" in item else None
        ),
    )


def _source_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(part).strip() for part in value if str(part).strip()]
    raise ConfigError(f"exclude_sources: expected a list of strings, got {value!r}")


def load_config(*, path: Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    if path is None:
        path = find_config_path(env)

    data: dict[str, Any] = _read_toml(path) if path is not None else {}

    state_dir = data.get("state_dir") or env.get("STATE_DIR") or DEFAULT_STATE_DIR
    config = Config(
        state_dir=Path(str(state_dir)),
        log_level=str(data.get("log_level") or env.get("LOG_LEVEL") or "INFO").upper(),
        config_path=path,
    )

    lb = data.get("listenbrainz") or {}
    if not isinstance(lb, dict):
        raise ConfigError("listenbrainz: expected a table")
    config.listenbrainz = ListenBrainzConfig(
        token=_read_secret(lb, env, "token", "LISTENBRAINZ_TOKEN"),
        url=str(
            lb.get("url") or env.get("LISTENBRAINZ_URL") or "https://api.listenbrainz.org"
        ).rstrip("/"),
        user=(lb.get("user") or env.get("LISTENBRAINZ_USER") or None),
        poll_interval=parse_duration(
            lb.get("poll_interval", env.get("LISTENBRAINZ_POLL_INTERVAL", "5m")),
            field_name="listenbrainz.poll_interval",
        ),
        overlap=parse_duration(lb.get("overlap", "10m"), field_name="listenbrainz.overlap"),
        backfill=str(lb.get("backfill") or env.get("LISTENBRAINZ_BACKFILL") or "latest:100"),
    )

    ingress = data.get("ingress") or {}
    if not isinstance(ingress, dict):
        raise ConfigError("ingress: expected a table")
    config.ingress = IngressConfig(
        listen=str(ingress.get("listen") or env.get("INGRESS_LISTEN") or DEFAULT_INGRESS_LISTEN),
        protocol=str(ingress.get("protocol") or env.get("INGRESS_PROTOCOL") or "listenbrainz")
        .strip()
        .lower(),
        token=_read_secret(ingress, env, "token", "INGRESS_TOKEN"),
        username=str(
            ingress.get("username") or env.get("INGRESS_USERNAME") or DEFAULT_INGRESS_USERNAME
        ),
        history_limit=int(
            ingress.get(
                "history_limit",
                env.get("INGRESS_HISTORY_LIMIT", DEFAULT_INGRESS_HISTORY_LIMIT),
            )
        ),
    )

    adapter = data.get("adapter") or {}
    if not isinstance(adapter, dict):
        raise ConfigError("adapter: expected a table")
    log_only_value = env.get("SLB_LOG_ONLY")
    if log_only_value is None:
        log_only_value = adapter.get("log_only", False)
    search_only_value = env.get("SLB_SEARCH_ONLY")
    if search_only_value is None:
        search_only_value = adapter.get("search_only", False)
    config.adapter = AdapterConfig(
        batch_size=int(adapter.get("batch_size", 50)),
        max_attempts=int(adapter.get("max_attempts", 12)),
        rate_limit=float(adapter.get("rate_limit", 5.0)),
        yield_time=parse_seconds(adapter.get("yield_time", 0.01), field_name="adapter.yield_time"),
        log_only=parse_bool(log_only_value, field_name="adapter.log_only"),
        search_only=parse_bool(search_only_value, field_name="adapter.search_only"),
    )

    servers_data = data.get("server") or []
    if isinstance(servers_data, dict):
        servers_data = [servers_data]
    if not isinstance(servers_data, list):
        raise ConfigError("server: expected one or more [[server]] tables")

    config.servers = [_server_from(item, index) for index, item in enumerate(servers_data)]

    if not config.servers and env.get("SUBSONIC_URL"):
        config.servers.append(
            ServerConfig(
                name=env.get("SUBSONIC_NAME", "subsonic"),
                url=env["SUBSONIC_URL"],
                enabled=parse_bool(
                    env.get("SUBSONIC_ENABLED", "true"), field_name="SUBSONIC_ENABLED"
                ),
                auth=env.get("SUBSONIC_AUTH", "apikey").lower(),
                api_key=Secret(env["SUBSONIC_API_KEY"]) if env.get("SUBSONIC_API_KEY") else None,
                username=env.get("SUBSONIC_USERNAME"),
                password=Secret(env["SUBSONIC_PASSWORD"]) if env.get("SUBSONIC_PASSWORD") else None,
                client_name=env.get("SUBSONIC_CLIENT_NAME", DEFAULT_CLIENT_NAME),
                api_version=env.get("SUBSONIC_API_VERSION", DEFAULT_API_VERSION),
                verify_tls=parse_bool(
                    env.get("SUBSONIC_VERIFY_TLS", "true"), field_name="SUBSONIC_VERIFY_TLS"
                ),
                kind=normalise_kind(env.get("SUBSONIC_KIND")),
                proxy_url=(
                    str(env["SUBSONIC_PROXY_URL"]).strip().rstrip("/")
                    if env.get("SUBSONIC_PROXY_URL") and str(env["SUBSONIC_PROXY_URL"]).strip()
                    else None
                ),
                exclude_sources=(
                    _source_list(env["SUBSONIC_EXCLUDE_SOURCES"])
                    if "SUBSONIC_EXCLUDE_SOURCES" in env
                    else None
                ),
            )
        )

    # Structure from the file, secret from the environment: the common single-server case.
    # With several servers the variable cannot identify one, so per-server secrets must come
    # from the file; ignoring it is more predictable than applying it to an arbitrary server.
    if len(config.servers) == 1 and env.get("SUBSONIC_API_KEY"):
        config.servers[0].api_key = Secret(env["SUBSONIC_API_KEY"])

    return config
