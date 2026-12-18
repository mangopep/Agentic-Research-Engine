# SeaweedFS, reduced to the one program this project runs, on a current base.
# Only the S3 port listens beyond the container. Decision and risks: docs/adr/0010-object-storage.md
#
# The program is built here from the pinned upstream source (release 4.58, commit checked below), as upstream
# builds it (CGO off, no extra tags), with one change: golang.org/x/net is raised to v0.64.0, which fixes
# CVE-2026-97044 and CVE-2026-97047 that the 4.58 release still carries. Go 1.27.5 fixes the standard
# library findings of 4.56. Go's module checksums (go.sum, `go mod verify`) check every dependency.
# Return to the upstream image when a release has x/net 0.64.0 or later.
FROM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS upstream
RUN apk add --no-cache git
# GitHub sometimes resets a connection (seen in CI): try three times, then fail. The commit is checked either way.
RUN for attempt in 1 2 3; do \
        rm -rf /src && git clone --quiet --depth 1 --branch 4.58 https://github.com/seaweedfs/seaweedfs /src && break; \
        [ "$attempt" -lt 3 ] && sleep $((attempt * 5)); \
    done \
    && test "$(git -C /src rev-parse HEAD)" = de24ffb097c85e6db7facb198439db38c8952b3a
WORKDIR /src
RUN go get golang.org/x/net@v0.64.0 \
    && go mod verify \
    && CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o /weed ./weed

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0
# Debian, not Alpine: the newest Alpine packages (3.23, 3.24 and edge) hold BusyBox 1.37.0-r31, which has two
# HIGH findings whose fixes no repository has published. Everything is upgraded to what Debian has today.
RUN apt-get update \
    && apt-get upgrade --yes --no-install-recommends \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10002 seaweed \
    && useradd --system --uid 10002 --gid seaweed --no-create-home --shell /usr/sbin/nologin seaweed \
    && mkdir /data && chown seaweed:seaweed /data \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +
COPY --from=upstream /weed /usr/local/bin/weed
COPY start.sh /usr/local/bin/start-objectstore
USER 10002:10002
EXPOSE 8333
# Looks for the listener without connecting: a bare connection to a TLS port is logged as an error.
# Port 8333 is 208D in hexadecimal; state 0A is listening.
HEALTHCHECK --interval=5s --timeout=3s --retries=20 CMD grep -qE ':208D [0-9A-F:]+ 0A ' /proc/net/tcp /proc/net/tcp6
ENTRYPOINT ["sh", "/usr/local/bin/start-objectstore"]
