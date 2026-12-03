#!/bin/sh
# Master, volume and filer listen on loopback only. IAM, STS, the table catalogs, the admin
# server and telemetry are off. Credentials come from a mounted file.
set -eu
# Without a signing key the S3 gateway's gRPC port accepts unauthenticated administration.
WEED_JWT_FILER_SIGNING_KEY="$(cat "${SIGNING_KEY_FILE:-/run/secrets/objectstore_signing_key}")"
export WEED_JWT_FILER_SIGNING_KEY
exec /usr/local/bin/weed -logtostderr=true server \
  -dir=/data \
  -ip=127.0.0.1 -ip.bind=127.0.0.1 \
  -master.telemetry=false -master.volumeSizeLimitMB="${VOLUME_SIZE_MB:-1024}" -volume.max="${VOLUME_MAX:-20}" \
  -filer -iam=false \
  -s3 -s3.ip.bind=0.0.0.0 -s3.port=8333 -s3.config="${S3_CONFIG:-/run/secrets/objectstore_identities}" \
  -s3.iam=false -s3.port.iceberg=0 -s3.port.lance=0 -s3.allowDeleteBucketNotEmpty=false \
  -s3.concurrentUploadLimitMB=256
