"""Create the secret files the local Compose stack mounts. Existing files are never changed.

The object store's certificate is issued by a throwaway authority whose key is not kept. It is
for the local stack only; a production deployment supplies its own certificates and keys.

The directory is private to its owner. The files inside are world-readable so that the
unprivileged user in a container can read them through the mount.
"""

import base64
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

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
)
FERNET_KEY = "airflow_fernet_key"  # 32 random bytes, URL-safe base64, as Fernet requires
# The master key for encryption at rest. Losing it loses every stored object.
ENCRYPTION_KEY = "objectstore_encryption_key"
CERTIFICATES = ("objectstore_ca", "objectstore_tls_cert", "objectstore_tls_key")
# Storage keys per trust group: the application, reconciliation and backup.
ROLES = ("rw", "maint", "ro")
HOSTS = "DNS:objectstore,DNS:localhost,IP:127.0.0.1"
CERTIFICATE_DAYS = "365"


class SecretsError(Exception):
    pass


def _write(target: Path, content: str) -> None:
    target.touch(mode=0o600, exist_ok=False)
    target.write_text(content)
    target.chmod(0o644)


def _certificates(directory: Path) -> list[str]:
    """Issue the three files together, or none: a mixture would not verify."""
    present = [name for name in CERTIFICATES if (directory / name).exists()]
    if len(present) == len(CERTIFICATES):
        return []
    if present:
        raise SecretsError(f"only {', '.join(present)} exist; remove them to issue a new set")
    with tempfile.TemporaryDirectory() as temporary:
        work = Path(temporary)
        (work / "extensions").write_text(
            f"subjectAltName={HOSTS}\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n"
        )
        for command in (
            "req -x509 -newkey rsa:2048 -nodes -subj /CN=rag-engine-local-ca -keyout ca.key -out ca.crt "
            f"-days {CERTIFICATE_DAYS}",
            "req -newkey rsa:2048 -nodes -subj /CN=objectstore -keyout server.key -out server.csr",
            "x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out server.crt "
            f"-extfile extensions -days {CERTIFICATE_DAYS}",
        ):
            subprocess.run(  # noqa: S603  fixed arguments
                ["openssl", *command.split()],  # noqa: S607
                cwd=work,
                check=True,
                capture_output=True,
            )
        for name, source in zip(CERTIFICATES, ("ca.crt", "server.crt", "server.key"), strict=True):
            _write(directory / name, (work / source).read_text())
    return list(CERTIFICATES)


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
    return created + _certificates(directory)


def main(argv: list[str]) -> int:
    directory = Path(argv[0]) if argv else DIRECTORY
    created = create(directory)
    print(f"{directory}: created {', '.join(created)}" if created else f"{directory}: nothing to create")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
