"""Create the secret files the local Compose stack mounts. Existing files are never changed.

The object store's certificate is issued by a throwaway authority whose key is not kept. It is
for the local stack only; a production deployment supplies its own certificates and keys.

The directory is private to its owner. The files inside are world-readable so that the
unprivileged user in a container can read them through the mount.
"""

import base64
import json
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import bcrypt

DIRECTORY = Path(__file__).resolve().parent.parent / ".secrets"
NAMES = (
    "rag_database_password",
    "rag_api_token",
    "grafana_admin_password",
    "rag_s3_admin_secret_key",
    "objectstore_signing_key",
    # Airflow: its own metadata database, and the keys it signs and encrypts with.
    "airflow_database_password",
    "airflow_fernet_key",
    "airflow_jwt_secret",
    "airflow_api_secret_key",
    "airflow_admin_password",
    # Search: the administrator (never given to the application), and the two accounts it uses.
    "opensearch_admin_password",
    "rag_opensearch_indexer_password",
    "rag_opensearch_searcher_password",
)
FERNET_KEY = "airflow_fernet_key"  # 32 random bytes, URL-safe base64, as Fernet requires
# The master key for encryption at rest. Losing it loses every stored object.
ENCRYPTION_KEY = "objectstore_encryption_key"
CERTIFICATES = ("objectstore_ca", "objectstore_tls_cert", "objectstore_tls_key")
OPENSEARCH_CERTIFICATES = ("opensearch_ca", "opensearch_tls_cert", "opensearch_tls_key")
# Users of the search service, with bcrypt hashes of the passwords above, in the file OpenSearch loads.
OPENSEARCH_USERS = "opensearch_internal_users.yml"
# The health check of the search service reads its account from a curl configuration file, not a command line.
OPENSEARCH_HEALTH = "opensearch_health.curlrc"
OPENSEARCH_ACCOUNTS: tuple[tuple[str, str, list[str]], ...] = (
    ("admin", "opensearch_admin_password", ["admin"]),
    ("rag-indexer", "rag_opensearch_indexer_password", []),
    ("rag-searcher", "rag_opensearch_searcher_password", []),
)
# Storage keys per trust group: the application, reconciliation and backup.
ROLES = ("rw", "maint", "ro")
HOSTS = "DNS:objectstore,DNS:localhost,IP:127.0.0.1"
OPENSEARCH_HOSTS = "DNS:opensearch,DNS:localhost,IP:127.0.0.1"
CERTIFICATE_DAYS = "365"


class SecretsError(Exception):
    pass


def _write(target: Path, content: str) -> None:
    target.touch(mode=0o600, exist_ok=False)
    target.write_text(content)
    target.chmod(0o644)


def _issue(
    directory: Path, names: tuple[str, str, str], common_name: str, hosts: str, *, search: bool = False
) -> list[str]:
    """Issue a certificate authority, a server certificate and its key together, or none: a mixture would not
    verify. The authority's key is not kept. `search` makes the key PKCS#8 and the certificate usable by the
    server and, for the node talking to itself, as a client."""
    present = [name for name in names if (directory / name).exists()]
    if len(present) == len(names):
        return []
    if present:
        raise SecretsError(f"only {', '.join(present)} exist; remove them to issue a new set")
    usage = "serverAuth,clientAuth" if search else "serverAuth"
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        (work / "extensions").write_text(
            f"subjectAltName={hosts}\nbasicConstraints=CA:FALSE\nextendedKeyUsage={usage}\n"
        )
        commands = [
            "req -x509 -newkey rsa:2048 -nodes -subj /CN=rag-engine-local-ca -keyout ca.key -out ca.crt "
            f"-days {CERTIFICATE_DAYS}",
            f"req -newkey rsa:2048 -nodes -subj /CN={common_name} -keyout server.key -out server.csr",
            "x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt "
            f"-extfile extensions -days {CERTIFICATE_DAYS}",
        ]
        if search:
            commands.append("pkcs8 -topk8 -nocrypt -in server.key -out server.pk8")
        for command in commands:
            subprocess.run(  # noqa: S603  fixed arguments
                ["openssl", *command.split()],  # noqa: S607
                cwd=work,
                check=True,
                capture_output=True,
            )
        key = "server.pk8" if search else "server.key"
        for name, source in zip(names, ("ca.crt", "server.crt", key), strict=True):
            _write(directory / name, (work / source).read_text())
    return list(names)


def _certificates(directory: Path) -> list[str]:
    return _issue(directory, CERTIFICATES, "objectstore", HOSTS) + _issue(
        directory, OPENSEARCH_CERTIFICATES, "opensearch", OPENSEARCH_HOSTS, search=True
    )


def _opensearch_users(directory: Path) -> list[str]:
    """The internal users file, with a bcrypt hash of each account's password. Written once; the passwords are
    the files above, so a rotation means new passwords, a new file and a fresh search volume."""
    health = directory / OPENSEARCH_HEALTH
    made = []
    if not health.exists():
        searcher = (directory / "rag_opensearch_searcher_password").read_text().strip()
        _write(health, f'user = "rag-searcher:{searcher}"\n')
        made.append(OPENSEARCH_HEALTH)
    target = directory / OPENSEARCH_USERS
    if target.exists():
        return made
    lines = ["---", "_meta:", "  type: internalusers", "  config_version: 2", ""]
    for user, secret, roles in OPENSEARCH_ACCOUNTS:
        password = (directory / secret).read_text().strip().encode()
        hashed = bcrypt.hashpw(password, bcrypt.gensalt(rounds=12)).decode()
        lines += [
            f"{user}:",
            f'  hash: "{hashed}"',
            f"  backend_roles: {json.dumps(roles)}",
            f'  description: "{user}"',
            "",
        ]
    _write(target, "\n".join(lines))
    return [*made, OPENSEARCH_USERS]


def group_directories(directory: Path) -> None:
    """The mounted tree of group keys, inside the private directory."""
    directory.mkdir(mode=0o700, exist_ok=True)
    for path in (directory / "groups", *(directory / "groups" / role for role in ROLES)):
        path.mkdir(exist_ok=True)
        path.chmod(0o755)  # listed by the unprivileged user in a container


def create(directory: Path) -> list[str]:
    """Write each missing secret and return the names created."""
    group_directories(directory)
    created = []
    for name in (*NAMES, ENCRYPTION_KEY):
        target = directory / name
        if target.exists():
            continue
        # The encryption key must be 256 bits in hexadecimal.
        if name == ENCRYPTION_KEY:
            value = secrets.token_hex(32)
        elif name == FERNET_KEY:
            value = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        else:
            value = secrets.token_urlsafe(32)
        _write(target, value)
        created.append(name)
    return created + _certificates(directory) + _opensearch_users(directory)


def main(argv: list[str]) -> int:
    directory = Path(argv[0]) if argv else DIRECTORY
    created = create(directory)
    print(f"{directory}: created {', '.join(created)}" if created else f"{directory}: nothing to create")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
