"""The images the integration tests run, from registries that still serve them.

Docker Hub refuses this network's anonymous pulls: a cached image works until
the cache goes, then every container-backed test errors at create. Postgres
comes through Nexus's Docker Hub proxy (dockerhub.void42.internal); the daemon
pulling it must trust the void42 CA for that host. MinIO publishes no public
images any more (Docker Hub dropped the release, quay.io requires a login), so
it comes from the copy the cluster itself runs, mirrored into the Gitea
registry.
"""
POSTGRES_IMAGE = "dockerhub.void42.internal/library/postgres:16-alpine"
MINIO_IMAGE = "contribute.void42.internal/fontem/minio:RELEASE.2024-12-18T13-15-44Z"
