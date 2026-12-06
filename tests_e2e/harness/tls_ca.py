"""Ephemeral Root CA, leaf certificates, and CA bundle helpers for E2E TLS tests."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


@dataclass(frozen=True, slots=True)
class EphemeralTLSBundle:
    directory: Path
    ca_cert_pem: Path
    ca_key_pem: Path
    ca_bundle_pem: Path
    leaf_cert_pem: Path
    leaf_key_pem: Path
    leaf_chain_pem: Path
    sitecustomize_dir: Path


def create_ephemeral_tls_bundle(
    directory: Path,
    *,
    dns_names: tuple[str, ...] = (
        "localhost",
        "*.atlassian.net",
        "mock-jira.atlassian.net",
        "mock-conf.atlassian.net",
        "*.service-now.com",
        "mock-sn.service-now.com",
        "*.openai.test",
        "mock-model.openai.test",
        "api.groq.com",
        "ollama.com",
    ),
) -> EphemeralTLSBundle:
    """Generate an ephemeral X.509 Root CA + SAN leaf cert and combined CA bundle."""
    directory.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SWS E2E Test CA"),
            x509.NameAttribute(NameOID.COMMON_NAME, "SWS E2E Ephemeral Root CA"),
        ]
    )
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(private_key=ca_key, algorithm=hashes.SHA256())
    )

    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "SWS E2E Test Leaf"),
            x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1"),
        ]
    )
    san_entries: list[x509.GeneralName] = [
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        x509.IPAddress(ipaddress.IPv6Address("::1")),
    ]
    for name in dns_names:
        san_entries.append(x509.DNSName(name))

    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(leaf_subject)
        .issuer_name(ca_subject)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=7))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(private_key=ca_key, algorithm=hashes.SHA256())
    )

    ca_cert_bytes = ca_cert.public_bytes(serialization.Encoding.PEM)
    ca_key_bytes = ca_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    leaf_cert_bytes = leaf_cert.public_bytes(serialization.Encoding.PEM)
    leaf_key_bytes = leaf_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )

    ca_cert_pem = directory / "ca.pem"
    ca_key_pem = directory / "ca-key.pem"
    ca_bundle_pem = directory / "ca-bundle.pem"
    leaf_cert_pem = directory / "leaf.pem"
    leaf_key_pem = directory / "leaf-key.pem"
    leaf_chain_pem = directory / "leaf-chain.pem"

    ca_cert_pem.write_bytes(ca_cert_bytes)
    ca_key_pem.write_bytes(ca_key_bytes)
    leaf_cert_pem.write_bytes(leaf_cert_bytes)
    leaf_key_pem.write_bytes(leaf_key_bytes)
    leaf_chain_pem.write_bytes(leaf_cert_bytes + ca_cert_bytes)

    certifi_pem = Path(certifi.where()).read_bytes()
    ca_bundle_pem.write_bytes(certifi_pem + b"\n" + ca_cert_bytes)

    sitecustomize_dir = directory / "sitecustomize_hook"
    sitecustomize_dir.mkdir(parents=True, exist_ok=True)
    (sitecustomize_dir / "sitecustomize.py").write_text(
        (
            "import os\n"
            "_bundle = os.environ.get('SWS_E2E_CA_BUNDLE', '').strip()\n"
            "if _bundle:\n"
            "    try:\n"
            "        import certifi\n"
            "        certifi.where = lambda: _bundle\n"
            "    except ImportError:\n"
            "        pass\n"
        ),
        encoding="utf-8",
    )

    return EphemeralTLSBundle(
        directory=directory,
        ca_cert_pem=ca_cert_pem,
        ca_key_pem=ca_key_pem,
        ca_bundle_pem=ca_bundle_pem,
        leaf_cert_pem=leaf_cert_pem,
        leaf_key_pem=leaf_key_pem,
        leaf_chain_pem=leaf_chain_pem,
        sitecustomize_dir=sitecustomize_dir,
    )
