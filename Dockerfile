# One image for both processes: the API (default) and the worker.
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
# Dependencies first, so that a source change does not reinstall them.
COPY pyproject.toml uv.lock README.md LICENSE ./
# The `rerank` extra (a small ONNX cross-encoder for Quick passage checks) is part of the image; the model file
# itself is fetched on first start into a volume, never into the image. Build with --build-arg EXTRAS= to omit it.
ARG EXTRAS="--extra rerank"
RUN uv sync --locked --no-dev --no-install-project $EXTRAS
COPY src ./src
RUN uv sync --locked --no-dev --no-editable $EXTRAS

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
# The application needs no package manager at run time; removing it removes its advisories.
# libzstd1 is upgraded until a base image includes the fix for CVE-2026-124851, and OpenSSL until
# one includes the fixes for CVE-2026-107494 and CVE-2026-124709 (3.5.10-1~deb13u1). The C library is
# upgraded for CVE-2026-136270 (2.41-12+deb13u6), and shadow-utils for CVE-2026-150246 (1:4.17.5-0+deb13u1).
# Nothing here needs to change user, so no program keeps its set-user-ID or set-group-ID bit.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends --only-upgrade libc-bin libc6 libzstd1 libssl3t64 openssl openssl-provider-legacy login.defs passwd \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall --yes pip \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} + \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home app \
    && mkdir /models && chown 10001:10001 /models
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY prompts /app/prompts
ARG BUILD_COMMIT=unknown
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    RAG_BUILD_COMMIT=$BUILD_COMMIT
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "rag_engine.apps.api"]
