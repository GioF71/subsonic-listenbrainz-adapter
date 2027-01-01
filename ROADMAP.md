# Roadmap

Public list of planned tasks and features. Items are added as they are identified and moved to
**Done** when shipped.

## Next

- [ ] **Publish to PyPI**
  - Finalize package metadata and README for the public release.
  - Add a release workflow using GitHub Trusted Publishing on version tags to build the sdist
    and wheel and upload them to PyPI.
  - Verify installation with `pip install subsonic-listenbrainz-adapter` and the `slb` CLI.

## Planned

- Nothing scheduled yet.

## Done

- [x] Serve mode with ListenBrainz- and Maloja-compatible HTTP ingress.
- [x] Poll mode (`slb run` / `slb sync`) with backfill policies.
- [x] Conservative MusicBrainz-first matching with an authoritative SQLite delivery ledger.
- [x] Multi-platform container images on Docker Hub and GitHub Container Registry (`ghcr.io`).
