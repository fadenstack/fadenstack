FROM node:26-alpine AS development-dependencies-env
COPY . /app
WORKDIR /app
RUN npm ci

FROM node:26-alpine AS production-dependencies-env
COPY ./package.json package-lock.json /app/
WORKDIR /app
RUN npm ci --omit=dev

# Help, built from the core's docs (docs/help and docs/theme, the named build context "docs"): the console
# serves it at /help, so every install has the help of its own release, offline too.
FROM python:3.15-slim AS help-env
RUN pip install --no-cache-dir zensical==0.0.67
COPY --from=docs help /docs/help
COPY --from=docs theme /docs/theme
RUN python /docs/help/scripts/build.py --target console --out /help-build --build

FROM node:26-alpine AS build-env
COPY . /app/
COPY --from=development-dependencies-env /app/node_modules /app/node_modules
WORKDIR /app
RUN npm run build

FROM node:26-alpine
# The Alpine packages' fixes (zlib 1.3.2-r1 had a critical advisory, ALPINE-CVE-2026-4738). Node.js starts the server
# by itself (CMD below), so npm and the packages inside it are not in this image. docker-build-reusable.yml passes the
# time of a release as SYSTEM_UPDATE: a layer from the build cache would hold the fixes of the day it was made.
ARG SYSTEM_UPDATE=
RUN echo "Alpine's updates: ${SYSTEM_UPDATE:-from the build cache, if it has them}" \
    && apk upgrade --no-cache \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/bin/npm /usr/local/bin/npx
COPY ./package.json package-lock.json /app/
COPY ./LICENSE ./NOTICE /app/
COPY --from=production-dependencies-env /app/node_modules /app/node_modules
COPY --from=build-env /app/build /app/build
COPY --from=help-env /help-build/site /app/build/client/help
WORKDIR /app
# What the image is, as GHCR shows it (the same as .github/workflows/docker-publish.yml; cli/tests/test_image_labels.py).
LABEL org.opencontainers.image.title="Fadenstack console" \
      org.opencontainers.image.description="The Fadenstack console: the web interface for chat and for administering a Fadenstack installation, served by Node.js (React Router). It also serves the Help pages of its own release at /help, so they are there without internet access." \
      org.opencontainers.image.source="https://github.com/fadenstack/fadenstack" \
      org.opencontainers.image.licenses="Apache-2.0"
# The same as "npm run start" (package.json).
CMD ["node", "node_modules/@react-router/serve/bin.js", "./build/server/index.js"]
