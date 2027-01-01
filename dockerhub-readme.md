# Subsonic ListenBrainz Adapter

A scrobble bridge for Subsonic/OpenSubsonic music servers such as LMS and Navidrome. It accepts
ListenBrainz- and Maloja-compatible scrobbles over HTTP, matches each listen against your
library, and delivers it to one or more configured servers. A local SQLite database tracks
deliveries so restarts and retries do not duplicate scrobbles.

- Source code and full documentation: https://github.com/GioF71/subsonic-listenbrainz-adapter
- Example configuration: https://github.com/GioF71/subsonic-listenbrainz-adapter/blob/main/config.example.toml
- GitHub Container Registry: https://github.com/GioF71/subsonic-listenbrainz-adapter/pkgs/container/subsonic-listenbrainz-adapter
  (`ghcr.io/giof71/subsonic-listenbrainz-adapter`)
- Licence: MIT

## Platforms

Multi-platform images are published for:

- `linux/amd64`
- `linux/arm64/v8`
- `linux/arm/v7`

Images are available from Docker Hub (`giof71/subsonic-listenbrainz-adapter`) and GitHub
Container Registry (`ghcr.io/giof71/subsonic-listenbrainz-adapter`) with the same tags.

## Quick start

Serve mode is the default and does not require a command. The container listens on port `9078`
and stores its SQLite database under `/data`.

```console
docker run -d \
  --name slb \
  --restart unless-stopped \
  -p 9078:9078 \
  -v slb-data:/data \
  -e INGRESS_LISTEN=0.0.0.0:9078 \
  -e INGRESS_TOKEN=choose-a-secret \
  -e SUBSONIC_URL=https://music.example.com/lms/rest \
  -e SUBSONIC_API_KEY=your-api-key \
  giof71/subsonic-listenbrainz-adapter:latest
```

Point your scrobbler at the adapter using the configured ingress token. Use
`-e INGRESS_PROTOCOL=both` to expose both ListenBrainz and Maloja APIs; the default is
`listenbrainz`. Keep the ingress port on localhost, a trusted LAN or a container network.

To configure multiple servers or options in a file, mount a `config.toml` at
`/data/config.toml`:

```console
docker run -d \
  --name slb \
  --restart unless-stopped \
  -p 9078:9078 \
  -v slb-data:/data \
  -v ./config.toml:/data/config.toml:ro \
  giof71/subsonic-listenbrainz-adapter:latest
```

The image runs as a non-root user (`10001:10001`). Its data volume must be writable by that
user. When bind-mounting a host directory, run the container as your host user instead:

```console
docker run ... --user "$(id -u):$(id -g)" -v ./data:/data ...
```

In Compose, the same override is:

```yaml
services:
  slb:
    image: giof71/subsonic-listenbrainz-adapter:latest
    user: "${SLB_UID:-1000}:${SLB_GID:-1000}"
    volumes:
      - ./data:/data
```

## Configuration

The main environment variables for serve mode are:

| Variable | Purpose |
|---|---|
| `INGRESS_TOKEN` | Token/API key required from scrobble submitters |
| `INGRESS_LISTEN` | Bind address inside the container; use `0.0.0.0:9078` when publishing the port |
| `INGRESS_PROTOCOL` | `listenbrainz`, `maloja`, or `both` |
| `SUBSONIC_URL` | Subsonic/OpenSubsonic server base URL |
| `SUBSONIC_API_KEY` | Server API key |
| `SLB_LOG_ONLY` | `true` matches and logs listens without scrobbling to Subsonic |
| `SLB_SEARCH_ONLY` | `true` matches with `search3` only and skips the library index |

Run `doctor` to verify configuration and server connectivity:

```console
docker run --rm \
  -v slb-data:/data \
  -e INGRESS_TOKEN=choose-a-secret \
  -e SUBSONIC_URL=https://music.example.com/lms/rest \
  -e SUBSONIC_API_KEY=your-api-key \
  giof71/subsonic-listenbrainz-adapter:latest doctor
```

### Per-server exclusions with listenbrainz-proxy

LMS and Navidrome send fixed origin names (`LMS`, `navidrome`). If you run several servers of
the same kind, place each server's ListenBrainz endpoint behind its own
[listenbrainz-proxy](https://github.com/GioF71/listenbrainz-proxy) instance and use a distinct
marker for each:

```console
docker run -d --name listenbrainz-proxy-lms \
  -e LISTENBRAINZ_PROXY_MARKER=lms-shared \
  -e LISTENBRAINZ_PROXY_UPSTREAM_TOKEN=... \
  giof71/listenbrainz-proxy:latest
```

Use the matching marker in the adapter's `config.toml`:

```toml
[[server]]
name            = "lms-shared"
proxy_url       = "http://listenbrainz-proxy:8080"
exclude_sources = ["lms-shared"]
```

Point LMS at `http://proxy:8080` and Navidrome at `http://proxy:8080/1/`. The adapter skips
listens stamped with that marker so each server's own plays are not written back; `slb doctor`
checks the proxy marker via `/healthz`. Images are available as
`giof71/listenbrainz-proxy` on Docker Hub and `ghcr.io/giof71/listenbrainz-proxy`.

See the source README for all environment variables, config file options, poll mode (`slb run` /
`slb sync`) and supported scrobbler integrations.
