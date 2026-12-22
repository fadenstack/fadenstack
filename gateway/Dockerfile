ARG BASE_IMAGE=ghcr.io/fadenstack/base:latest
FROM ${BASE_IMAGE} AS prod

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --inexact --no-install-project --no-dev

COPY . .

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --inexact --no-dev

# Pillow's wheel bundles Brotli 1.2.0 for WOFF2 fonts; swap in 1.2.1, built from the base image's pinned source
# (shared/base/pillow_brotli). The script stops the build when Pillow ships Brotli 1.2.1 or later: then drop this.
RUN test -f /usr/local/share/faden/pillow-brotli/swap_pillow_brotli.py \
      || { echo 'the base image has no Brotli swap: build shared/base of this commit first' >&2; exit 1; } \
    && python /usr/local/share/faden/pillow-brotli/swap_pillow_brotli.py

# LiteLLM uses the model price list it ships instead of fetching one from
# GitHub on every start, and the list of Anthropic beta headers it ships
# instead of fetching one on the first request to a Claude model.
ENV LITELLM_LOCAL_MODEL_COST_MAP=True
ENV LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS=True

# What the image is, as GHCR shows it (the same as .github/workflows/docker-publish.yml; cli/tests/test_image_labels.py).
LABEL org.opencontainers.image.title="Fadenstack gateway" \
      org.opencontainers.image.description="The Fadenstack LLM gateway: the OpenAI-compatible API through which the console's chat, apps and agents reach the models. It routes each request to the provider or cluster that serves the model, applies the installation's policies on the way (personal data masked by the PII module, tool rules and approvals) and records usage." \
      org.opencontainers.image.source="https://github.com/fadenstack/fadenstack" \
      org.opencontainers.image.licenses="Apache-2.0"

CMD ["/usr/local/bin/python", "-m", "faden_gateway"]

FROM prod AS dev

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --all-groups
