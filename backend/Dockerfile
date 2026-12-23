ARG BASE_IMAGE=ghcr.io/fadenstack/base:latest
FROM ${BASE_IMAGE} AS prod

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --inexact --no-install-project --no-dev

COPY . .

# The runtime manifests pin the images clusters run. The runtime image's
# build writes them beside this directory (../runtime-image), so
# they come in as a named build context -- compose's additional_contexts,
# CI's build-contexts. Every runtime-manifest*.json is one runtime the
# backend can hand out; without them no machine can run a cluster.
COPY --from=runtime_manifests runtime-manifest*.json runtime-image/

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev

# Pillow's wheel bundles Brotli 1.2.0 for WOFF2 fonts; swap in 1.2.1, built from the base image's pinned source
# (shared/base/pillow_brotli). The script stops the build when Pillow ships Brotli 1.2.1 or later: then drop this.
RUN test -f /usr/local/share/faden/pillow-brotli/swap_pillow_brotli.py \
      || { echo 'the base image has no Brotli swap: build shared/base of this commit first' >&2; exit 1; } \
    && python /usr/local/share/faden/pillow-brotli/swap_pillow_brotli.py

# What the image is, as GHCR shows it (the same as .github/workflows/docker-publish.yml; cli/tests/test_image_labels.py).
LABEL org.opencontainers.image.title="Fadenstack backend" \
      org.opencontainers.image.description="The Fadenstack backend: the API behind the Fadenstack console. It keeps the installation's people, teams, agents, model providers, clusters, machines and settings in PostgreSQL, talks to the node agents on the machines, and runs the installation's background work, such as the daily update check." \
      org.opencontainers.image.source="https://github.com/fadenstack/fadenstack" \
      org.opencontainers.image.licenses="Apache-2.0"

CMD ["/usr/local/bin/python", "-m", "faden_backend"]

FROM prod AS dev

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --all-groups
