"""The server's own TLS certificate, created once and kept in DATA_DIR/tls.

The TV app has a copy of the certificate built in and trusts only it (pinning),
so no certificate authority is involved and nobody else can pose as the server.
The certificate lasts 20 years. If the key is lost, a new one is made and the
app must be rebuilt with the new certificate, so back up DATA_DIR.

Browsers (the /watch page, port 8789) can't use that certificate: Apple devices refuse
any server certificate valid for more than 825 days, even one the user trusts. So the
server also keeps a small certificate authority of its own, "House Tuner Home (main server)" or "(backup server)" (20 years,
limited by name constraints to this server's addresses), which each phone or computer
installs once, and a browser certificate it signs, renewed here well before it expires.

Run as `python -m app.tls` before starting the server (see start.sh).
"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

VALID_DAYS = 365 * 20
WEB_VALID_DAYS = 800  # under Apple's 825-day limit
WEB_RENEW_DAYS = 120


def tls_paths(data_dir: Path) -> tuple[Path, Path]:
    d = data_dir / "tls"
    return d / "server.key", d / "server.crt"


def check_code(data_dir: Path) -> str:
    """A short code for the TVs' certificate, e.g. "4F2A-91C3": the first 8 hex digits of its
    SHA-256 (over the DER bytes). A TV that found this server by itself shows the code of the
    certificate it was given, so someone can check the two match before approving it."""
    _, cert_path = tls_paths(data_dir)
    try:
        der = x509.load_pem_x509_certificate(cert_path.read_bytes()).public_bytes(serialization.Encoding.DER)
    except (OSError, ValueError):
        return ""
    h = hashlib.sha256(der).hexdigest()[:8].upper()
    return f"{h[:4]}-{h[4:]}"


def ensure_certificate(data_dir: Path, san_ips: list[str], san_names: list[str]) -> bool:
    """Create the key and certificate if missing. Returns True if it created them."""
    key_path, cert_path = tls_paths(data_dir)
    if key_path.exists() and cert_path.exists():
        return False
    key_path.parent.mkdir(parents=True, exist_ok=True)

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "House Tuner server"),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "House Tuner"),
    ])
    sans: list[x509.GeneralName] = [x509.IPAddress(ipaddress.ip_address(ip)) for ip in san_ips]
    sans += [x509.DNSName(n) for n in san_names]
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=False, content_commitment=False,
                data_encipherment=False, key_agreement=True, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return True


def web_paths(data_dir: Path) -> dict[str, Path]:
    d = data_dir / "tls"
    return {"ca_key": d / "web-ca.key", "ca_crt": d / "web-ca.crt", "key": d / "web.key", "crt": d / "web.crt"}


def _write_key(path: Path, key) -> None:
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()))
    path.chmod(0o600)


def _sans(san_ips: list[str], san_names: list[str]) -> list[x509.GeneralName]:
    return [x509.IPAddress(ipaddress.ip_address(ip)) for ip in san_ips] + [x509.DNSName(n) for n in san_names]


def home_ca_name(role: str) -> str:
    """Each server's authority says which server it is: they look alike on a phone otherwise."""
    return f"House Tuner Home ({'backup' if role == 'standby' else 'main'} server)"


def ensure_web_certificate(data_dir: Path, san_ips: list[str], san_names: list[str], now: datetime | None = None,
                           ca_name: str = "House Tuner Home (main server)") -> str:
    """Create the home certificate authority if missing, and (re)issue the browser
    certificate when missing, within WEB_RENEW_DAYS of expiring, or for other addresses.
    Returns "" when nothing changed, else what was done."""
    p = web_paths(data_dir)
    p["ca_key"].parent.mkdir(parents=True, exist_ok=True)
    now = now or datetime.now(timezone.utc)
    done = []
    current_name = ""
    if p["ca_crt"].exists():
        cns = x509.load_pem_x509_certificate(p["ca_crt"].read_bytes()).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        current_name = str(cns[0].value) if cns else ""
    if not (p["ca_key"].exists() and p["ca_crt"].exists()) or current_name != ca_name:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        ca_subject = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, ca_name),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "House Tuner"),
        ])
        # Only good for this server's own addresses: even if its key leaked, it couldn't
        # vouch for any other website.
        permitted: list[x509.GeneralName] = [
            x509.IPAddress(ipaddress.ip_network(f"{ip}/{32 if ipaddress.ip_address(ip).version == 4 else 128}"))
            for ip in san_ips
        ] + [x509.DNSName(n) for n in san_names]
        ca = (
            x509.CertificateBuilder()
            .subject_name(ca_subject).issuer_name(ca_subject)
            .public_key(ca_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=VALID_DAYS))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(
                digital_signature=False, key_encipherment=False, content_commitment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=True,
                crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256())
        )
        _write_key(p["ca_key"], ca_key)
        p["ca_crt"].write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        p["crt"].unlink(missing_ok=True)  # issued by an old authority
        done.append(f"created the {ca_name} certificate authority")
    ca = x509.load_pem_x509_certificate(p["ca_crt"].read_bytes())
    ca_key = serialization.load_pem_private_key(p["ca_key"].read_bytes(), None)
    want = _sans(san_ips, san_names)
    if p["key"].exists() and p["crt"].exists():
        cur = x509.load_pem_x509_certificate(p["crt"].read_bytes())
        try:
            have = list(cur.extensions.get_extension_for_class(x509.SubjectAlternativeName).value)
        except x509.ExtensionNotFound:
            have = []
        fresh = cur.not_valid_after_utc - now > timedelta(days=WEB_RENEW_DAYS)
        if fresh and set(map(str, have)) == set(map(str, want)) and cur.issuer == ca.subject:
            return "; ".join(done)
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "House Tuner")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=WEB_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(want), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(
            digital_signature=True, key_encipherment=False, content_commitment=False,
            data_encipherment=False, key_agreement=True, key_cert_sign=False,
            crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _write_key(p["key"], key)
    p["crt"].write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    done.append(f"issued the browser certificate (until {cert.not_valid_after_utc:%Y-%m-%d})")
    return "; ".join(done)


def main() -> None:
    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    ips = [ip.strip() for ip in os.environ.get("TLS_IPS", "127.0.0.1").split(",") if ip.strip()]
    names = [n.strip() for n in os.environ.get("TLS_NAMES", "localhost").split(",") if n.strip()]
    if ensure_certificate(data_dir, ips, names):
        print(f"Created TLS certificate for {', '.join(ips + names)} in {data_dir / 'tls'}", file=sys.stderr)
    if did := ensure_web_certificate(data_dir, ips, names, ca_name=home_ca_name(os.environ.get("ROLE", "primary"))):
        print(f"Browser certificate: {did}", file=sys.stderr)


if __name__ == "__main__":
    main()
