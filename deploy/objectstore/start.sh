#!/bin/sh
# Master, volume and filer listen on loopback only. IAM, STS, the table catalogs, the admin
# server and telemetry are off. Keys and certificates come from mounted secrets. The S3 port
# serves TLS only, and objects are encrypted with a master key that is not on the data volume.
set -eu
# The name checks below use character ranges; in a UTF-8 locale some shells make a-z match capitals.
LC_ALL=C
export LC_ALL
secrets="${SECRETS_DIR:-/run/secrets}"
bucket="${BUCKET:-rag-documents}"
identities="${IDENTITIES_FILE:-/tmp/identities.json}"
groups="${GROUPS_DIR:-/run/groups}"

# Refuses anything that could change the meaning of the JSON below.
read_key() {
  value="$(cat "$1")"
  case "$value" in
    "" | *[!A-Za-z0-9_-]*) echo "secret ${1##*/} must contain only letters, digits, _ and -" >&2; return 1 ;;
  esac
  printf '%s' "$value"
}
key() { read_key "$secrets/$1"; }
admin="$(key rag_s3_admin_secret_key)"

# One identity for each trust group and role, limited to the group's own prefix. The roles are
# separate so that each key can be given out and revoked on its own. SeaweedFS's "write" includes
# delete.
group_identities=""
for role in rw maint ro; do
  for file in "$groups/$role"/*; do
    [ -f "$file" ] || continue
    group="${file##*/}"
    case "$group" in
      [!a-z]* | *[!a-z0-9-]*) echo "invalid trust group name: $group" >&2; exit 1 ;;
    esac
    [ "${#group}" -le 31 ] || { echo "invalid trust group name: $group" >&2; exit 1; }
    secret="$(read_key "$file")"
    scope="$bucket/$group/*"
    actions="\"Read:$scope\", \"List:$scope\""
    [ "$role" = ro ] || actions="$actions, \"Write:$scope\""
    group_identities="$group_identities,
  {\"name\": \"$group-$role\", \"credentials\": [{\"accessKey\": \"$group-$role\", \"secretKey\": \"$secret\"}],
   \"actions\": [$actions]}"
  done
done
# Without a signing key the S3 gateway's gRPC port accepts unauthenticated administration.
WEED_JWT_FILER_SIGNING_KEY="$(key objectstore_signing_key)"

# Built at each start, in memory (/tmp is a tmpfs), so no second copy of the keys is kept.
# The application has no bucket-wide identity: every key is a trust group's, limited to its own
# prefix. The administrator creates the bucket and is not given to any application process.
(
  umask 077
  cat > "$identities" <<JSON
{"identities": [
  {"name": "rag-admin", "credentials": [{"accessKey": "rag-admin", "secretKey": "$admin"}],
   "actions": ["Admin"]}$group_identities
]}
JSON
)

export WEED_JWT_FILER_SIGNING_KEY
kek="$(key objectstore_encryption_key)"
if [ "${#kek}" -ne 64 ] || case "$kek" in *[!0-9a-f]*) true ;; *) false ;; esac; then
  echo "secret objectstore_encryption_key must be 64 hexadecimal characters" >&2
  exit 1
fi
export WEED_S3_SSE_KEK="$kek"
for file in objectstore_tls_cert objectstore_tls_key; do
  [ -s "$secrets/$file" ] || { echo "secret $file is missing" >&2; exit 1; }
done
# Capacity metrics are served on port 9327 for the application, on the private storage network
# only (the port is never published). They carry volume counts, not object names.
# Runtime profiling (pprof) is off. It is switched on only for memory investigations by setting
# WEED_PROFILE, and its port is not published.
# shellcheck disable=SC2086
exec "${WEED:-/usr/local/bin/weed}" -logtostderr=true server ${WEED_PROFILE:+-debug -debug.port=6060} \
  -dir=/data \
  -ip=127.0.0.1 -ip.bind=127.0.0.1 -metricsPort=9327 -metricsIp=0.0.0.0 \
  -master.telemetry=false -master.volumeSizeLimitMB="${VOLUME_SIZE_MB:-1024}" -volume.max="${VOLUME_MAX:-20}" \
  -filer -iam=false \
  -s3 -s3.ip.bind=0.0.0.0 -s3.port=8333 -s3.config="$identities" \
  -s3.cert.file="$secrets/objectstore_tls_cert" -s3.key.file="$secrets/objectstore_tls_key" \
  -s3.iam=false -s3.port.iceberg=0 -s3.port.lance=0 -s3.allowDeleteBucketNotEmpty=false \
  -s3.concurrentUploadLimitMB=256
