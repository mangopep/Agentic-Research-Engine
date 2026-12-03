# The official image with security updates applied, running unprivileged from the start.
# Its `gosu` binary, used only to drop root, is built with a vulnerable Go release, so it is removed.
FROM postgres:18-alpine@sha256:0115267ab5a509022df9319c77be365cef335adb71556c75f60f5360ee247e71
RUN apk upgrade --no-cache \
    && rm /usr/local/bin/gosu
USER postgres
