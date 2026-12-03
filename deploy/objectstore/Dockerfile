# SeaweedFS, reduced to the one program this project runs, on a current base.
# Only the S3 port listens beyond the container. Decision and risks: docs/adr/0010-object-storage.md
FROM chrislusf/seaweedfs:4.56@sha256:01e431db4f26c46be5c9a038e52931e7a067066b4d1fa3cbf08f720481f8466d AS upstream

FROM alpine:3.23@sha256:469c9ea410b9215eaee7976ba6c0639039b444be8e5d638f7abbada189971eb2
RUN apk upgrade --no-cache \
    && addgroup -S -g 10002 seaweed && adduser -S -D -H -u 10002 -G seaweed seaweed \
    && mkdir /data && chown seaweed:seaweed /data \
    && find / -xdev -type f -perm /6000 -exec chmod a-s {} +
COPY --from=upstream /usr/bin/weed /usr/local/bin/weed
COPY start.sh /usr/local/bin/start-objectstore
USER 10002:10002
EXPOSE 8333
# Looks for the listener without connecting: a bare connection to a TLS port is logged as an error.
HEALTHCHECK --interval=5s --timeout=3s --retries=20 CMD netstat -ltn | grep -q ':8333 '
ENTRYPOINT ["sh", "/usr/local/bin/start-objectstore"]
