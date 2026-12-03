#!/bin/sh
# Master, volume and filer listen on loopback only. IAM, STS, the table catalogs, the admin
# server and telemetry are off. Keys come from mounted secrets.
set -eu
secrets="${SECRETS_DIR:-/run/secrets}"
bucket="${BUCKET:-rag-documents}"
identities="${IDENTITIES_FILE:-/tmp/identities.json}"

# Refuses anything that could change the meaning of the JSON below.
key() {
  value="$(cat "$secrets/$1")"
  case "$value" in
    "" | *[!A-Za-z0-9_-]*) echo "secret $1 must contain only letters, digits, _ and -" >&2; return 1 ;;
  esac
  printf '%s' "$value"
}
engine="$(key rag_s3_secret_key)"
admin="$(key rag_s3_admin_secret_key)"

# Built at each start, in memory (/tmp is a tmpfs), so no second copy of the keys is kept.
# The engine may read, write and list its bucket. The administrator creates it.
(
  umask 077
  cat > "$identities" <<JSON
{"identities": [
  {"name": "rag-engine", "credentials": [{"accessKey": "rag-engine", "secretKey": "$engine"}],
   "actions": ["Read:$bucket", "Write:$bucket", "List:$bucket"]},
  {"name": "rag-admin", "credentials": [{"accessKey": "rag-admin", "secretKey": "$admin"}],
   "actions": ["Admin"]}
]}
JSON
)

# Without a signing key the S3 gateway's gRPC port accepts unauthenticated administration.
WEED_JWT_FILER_SIGNING_KEY="$(cat "$secrets/objectstore_signing_key")"
export WEED_JWT_FILER_SIGNING_KEY
exec "${WEED:-/usr/local/bin/weed}" -logtostderr=true server \
  -dir=/data \
  -ip=127.0.0.1 -ip.bind=127.0.0.1 \
  -master.telemetry=false -master.volumeSizeLimitMB="${VOLUME_SIZE_MB:-1024}" -volume.max="${VOLUME_MAX:-20}" \
  -filer -iam=false \
  -s3 -s3.ip.bind=0.0.0.0 -s3.port=8333 -s3.config="$identities" \
  -s3.iam=false -s3.port.iceberg=0 -s3.port.lance=0 -s3.allowDeleteBucketNotEmpty=false \
  -s3.concurrentUploadLimitMB=256
