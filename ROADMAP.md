# Roadmap

Planned tasks and features. Items move to Done once released.

## Next

- [ ] Publish to PyPI
  - Finalize package metadata and README for the release.
  - Add a release workflow using GitHub Trusted Publishing on version tags to build the sdist
    and wheel and upload them to PyPI.
  - Verify `pip install subsonic-listenbrainz-adapter` and the `slb` CLI.

## Planned

- Nothing scheduled yet.

## Done

- [x] Serve mode with ListenBrainz- and Maloja-compatible HTTP endpoints.
- [x] Poll mode (`slb run` / `slb sync`) with configurable backfill.
- [x] MusicBrainz-first matching with a SQLite delivery ledger.
- [x] Multi-platform images on Docker Hub and GitHub Container Registry (`ghcr.io`).
